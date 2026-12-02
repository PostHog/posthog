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
    ExplainRequestApi,
    LogsAlertConfigurationApi,
    LogsAlertConfigurationDetailApi,
    LogsAlertCreateDestinationApi,
    LogsAlertCreatedDestinationResponseApi,
    LogsAlertCustomizeDestinationApi,
    LogsAlertDeleteDestinationApi,
    LogsAlertDestinationResponseApi,
    LogsAlertDestinationSendApi,
    LogsAlertResetDestinationApi,
    LogsAlertResetDestinationResponseApi,
    LogsAlertSimulateRequestApi,
    LogsAlertSimulateResponseApi,
    LogsAlertsDestinationsSendsListParams,
    LogsAlertsEventsListParams,
    LogsAlertsListParams,
    LogsAnomalyScanRequestApi,
    LogsAnomalyScanResponseApi,
    LogsAttributesRetrieveParams,
    LogsContextRequestApi,
    LogsContextResponseApi,
    LogsExportCreate201,
    LogsHasLogsRetrieve200,
    LogsMetricRuleApi,
    LogsMetricRulesListParams,
    LogsNaturalLanguageQueryRequestApi,
    LogsNaturalLanguageQueryResponseApi,
    LogsRetentionRuleApi,
    LogsRetentionRuleNameSuggestionApi,
    LogsRetentionRuleReorderApi,
    LogsRetentionRuleSuggestNameApi,
    LogsRetentionRulesListParams,
    LogsRetentionRulesReorderCreateParams,
    LogsSamplingRuleApi,
    LogsSamplingRuleReorderApi,
    LogsSamplingRuleSimulateResponseApi,
    LogsSamplingRulesListParams,
    LogsSamplingRulesReorderCreateParams,
    LogsSeriesBandsRequestApi,
    LogsSeriesBandsResponseApi,
    LogsSigningSecretApi,
    LogsValuesRetrieveParams,
    LogsViewApi,
    LogsViewsListParams,
    PaginatedLogsAlertConfigurationListApi,
    PaginatedLogsAlertEventListApi,
    PaginatedLogsMetricRuleListApi,
    PaginatedLogsRetentionRuleListApi,
    PaginatedLogsSamplingRuleListApi,
    PaginatedLogsViewListApi,
    PatchedLogsAlertConfigurationApi,
    PatchedLogsMetricRuleApi,
    PatchedLogsRetentionRuleApi,
    PatchedLogsSamplingRuleApi,
    PatchedLogsViewApi,
    PatchedTeamLogsConfigApi,
    TasksRunsLogsRetrieveParams,
    TeamLogsConfigApi,
    _LogsAttributesResponseApi,
    _LogsCountRangesRequestApi,
    _LogsCountRangesResponseApi,
    _LogsCountRequestApi,
    _LogsCountResponseApi,
    _LogsFacetValuesRequestApi,
    _LogsFacetValuesResponseApi,
    _LogsGroupByRequestApi,
    _LogsGroupByResponseApi,
    _LogsImpactRequestApi,
    _LogsImpactResponseApi,
    _LogsPatternsDiffRequestApi,
    _LogsPatternsDiffResponseApi,
    _LogsPatternsRequestApi,
    _LogsPatternsResponseApi,
    _LogsQueryRequestApi,
    _LogsQueryResponseApi,
    _LogsServicesRequestApi,
    _LogsServicesResponseApi,
    _LogsSparklineBucketApi,
    _LogsSparklineRequestApi,
    _LogsValuesResponseApi,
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

export const getOrganizationsProjectsLogsConfigRetrieveUrl = (organizationId: string, id: number) => {
    return `/api/organizations/${organizationId}/projects/${id}/logs_config/`
}

/**
 * Manage logs product configuration for this project's canonical environment.
 * Members can read; writing requires project admin, matching the admin-only
 * settings UI. Mirrors the env-router action so /api/projects/:id/logs_config/
 * resolves alongside the legacy /api/environments/:id/logs_config/ alias.
 */
export const organizationsProjectsLogsConfigRetrieve = async (
    organizationId: string,
    id: number,
    options?: RequestInit
): Promise<TeamLogsConfigApi> => {
    return apiMutator<TeamLogsConfigApi>(getOrganizationsProjectsLogsConfigRetrieveUrl(organizationId, id), {
        ...options,
        method: 'GET',
    })
}

export const getOrganizationsProjectsLogsConfigPartialUpdateUrl = (organizationId: string, id: number) => {
    return `/api/organizations/${organizationId}/projects/${id}/logs_config/`
}

/**
 * Manage logs product configuration for this project's canonical environment.
 * Members can read; writing requires project admin, matching the admin-only
 * settings UI. Mirrors the env-router action so /api/projects/:id/logs_config/
 * resolves alongside the legacy /api/environments/:id/logs_config/ alias.
 */
export const organizationsProjectsLogsConfigPartialUpdate = async (
    organizationId: string,
    id: number,
    patchedTeamLogsConfigApi?: NonReadonly<PatchedTeamLogsConfigApi>,
    options?: RequestInit
): Promise<TeamLogsConfigApi> => {
    return apiMutator<TeamLogsConfigApi>(getOrganizationsProjectsLogsConfigPartialUpdateUrl(organizationId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTeamLogsConfigApi),
    })
}

export const getLogsAlertsListUrl = (projectId: string, params?: LogsAlertsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/alerts/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/alerts/`
}

export const logsAlertsList = async (
    projectId: string,
    params?: LogsAlertsListParams,
    options?: RequestInit
): Promise<PaginatedLogsAlertConfigurationListApi> => {
    return apiMutator<PaginatedLogsAlertConfigurationListApi>(getLogsAlertsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsAlertsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/alerts/`
}

export const logsAlertsCreate = async (
    projectId: string,
    logsAlertConfigurationApi?: NonReadonly<LogsAlertConfigurationApi>,
    options?: RequestInit
): Promise<LogsAlertConfigurationApi> => {
    return apiMutator<LogsAlertConfigurationApi>(getLogsAlertsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertConfigurationApi),
    })
}

export const getLogsAlertsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/`
}

export const logsAlertsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsAlertConfigurationDetailApi> => {
    return apiMutator<LogsAlertConfigurationDetailApi>(getLogsAlertsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLogsAlertsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/`
}

export const logsAlertsUpdate = async (
    projectId: string,
    id: string,
    logsAlertConfigurationApi?: NonReadonly<LogsAlertConfigurationApi>,
    options?: RequestInit
): Promise<LogsAlertConfigurationApi> => {
    return apiMutator<LogsAlertConfigurationApi>(getLogsAlertsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertConfigurationApi),
    })
}

export const getLogsAlertsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/`
}

export const logsAlertsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedLogsAlertConfigurationApi?: NonReadonly<PatchedLogsAlertConfigurationApi>,
    options?: RequestInit
): Promise<LogsAlertConfigurationApi> => {
    return apiMutator<LogsAlertConfigurationApi>(getLogsAlertsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLogsAlertConfigurationApi),
    })
}

export const getLogsAlertsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/`
}

export const logsAlertsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getLogsAlertsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLogsAlertsDestinationsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/destinations/`
}

/**
 * Create a notification destination for this alert. The returned `id` identifies the destination; delete it by passing that `id` in `destination_ids`. The alerts platform sends the destination's message itself, so `hog_function_ids` is empty until someone customizes the message. A PagerDuty destination opens an incident when the alert starts firing and resolves it when the firing ends, cooldown included. Terraform providers older than 1.0.32 get a 400 with code `terraform_provider_upgrade_required` and nothing is created.
 */
export const logsAlertsDestinationsCreate = async (
    projectId: string,
    id: string,
    logsAlertCreateDestinationApi: LogsAlertCreateDestinationApi,
    options?: RequestInit
): Promise<LogsAlertCreatedDestinationResponseApi> => {
    return apiMutator<LogsAlertCreatedDestinationResponseApi>(getLogsAlertsDestinationsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertCreateDestinationApi),
    })
}

export const getLogsAlertsDestinationsCustomizeCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/destinations/customize/`
}

/**
 * Make a destination's message editable. A destination that sends the standard message from the alerts platform gets HogFunctions with that message, one per event kind, and stops sending from the platform. A destination that already has HogFunctions keeps them. Returns the HogFunction IDs to edit.
 */
export const logsAlertsDestinationsCustomizeCreate = async (
    projectId: string,
    id: string,
    logsAlertCustomizeDestinationApi?: LogsAlertCustomizeDestinationApi,
    options?: RequestInit
): Promise<LogsAlertDestinationResponseApi> => {
    return apiMutator<LogsAlertDestinationResponseApi>(getLogsAlertsDestinationsCustomizeCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertCustomizeDestinationApi),
    })
}

export const getLogsAlertsDestinationsDeleteCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/destinations/delete/`
}

/**
 * Delete a notification destination by deleting its HogFunction group atomically.
 */
export const logsAlertsDestinationsDeleteCreate = async (
    projectId: string,
    id: string,
    logsAlertDeleteDestinationApi?: LogsAlertDeleteDestinationApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLogsAlertsDestinationsDeleteCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertDeleteDestinationApi),
    })
}

export const getLogsAlertsDestinationsResetCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/destinations/reset/`
}

/**
 * Send a customized destination's standard message again. Its HogFunctions are deleted, with their edits, and the alerts platform sends it from then on. Only an alert the alerts platform checks can be reset.
 */
export const logsAlertsDestinationsResetCreate = async (
    projectId: string,
    id: string,
    logsAlertResetDestinationApi: LogsAlertResetDestinationApi,
    options?: RequestInit
): Promise<LogsAlertResetDestinationResponseApi> => {
    return apiMutator<LogsAlertResetDestinationResponseApi>(getLogsAlertsDestinationsResetCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertResetDestinationApi),
    })
}

export const getLogsAlertsDestinationsSendsListUrl = (
    projectId: string,
    id: string,
    params: LogsAlertsDestinationsSendsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/alerts/${id}/destinations/sends/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/alerts/${id}/destinations/sends/`
}

/**
 * The last messages sent to one destination of this alert in the past 7 days, newest first, on both delivery paths, with whether each one succeeded.
 */
export const logsAlertsDestinationsSendsList = async (
    projectId: string,
    id: string,
    params: LogsAlertsDestinationsSendsListParams,
    options?: RequestInit
): Promise<LogsAlertDestinationSendApi[]> => {
    return apiMutator<LogsAlertDestinationSendApi[]>(getLogsAlertsDestinationsSendsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsAlertsEventsListUrl = (projectId: string, id: string, params?: LogsAlertsEventsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/alerts/${id}/events/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/alerts/${id}/events/`
}

/**
 * Paginated event history for this alert, newest first. Returns state transitions, errored checks, and user-initiated control-plane rows (reset, enable/disable, snooze/unsnooze, threshold change) — quiet no-op check rows (where state didn't change and there was no error) are filtered out since only the last 10 are kept and they carry no forensic value. Optional `?kind=...` narrows to a single kind. For an alert the alerts platform evaluates, checks since it took the alert over come from the platform's check history. So do control-plane rows from the oldest one the platform recorded onward.
 */
export const logsAlertsEventsList = async (
    projectId: string,
    id: string,
    params?: LogsAlertsEventsListParams,
    options?: RequestInit
): Promise<PaginatedLogsAlertEventListApi> => {
    return apiMutator<PaginatedLogsAlertEventListApi>(getLogsAlertsEventsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsAlertsResetCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/alerts/${id}/reset/`
}

/**
 * Reset a broken alert. Clears the consecutive-failure counter and schedules an immediate recheck.
 */
export const logsAlertsResetCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsAlertConfigurationApi> => {
    return apiMutator<LogsAlertConfigurationApi>(getLogsAlertsResetCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getLogsAlertsSimulateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/alerts/simulate/`
}

/**
 * Simulate a logs alert on historical data using the full state machine. Read-only — no alert check records are created.
 */
export const logsAlertsSimulateCreate = async (
    projectId: string,
    logsAlertSimulateRequestApi: LogsAlertSimulateRequestApi,
    options?: RequestInit
): Promise<LogsAlertSimulateResponseApi> => {
    return apiMutator<LogsAlertSimulateResponseApi>(getLogsAlertsSimulateCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAlertSimulateRequestApi),
    })
}

export const getLogsAnomaliesScanCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/anomalies/scan/`
}

/**
 * Runs anomaly detection on demand over one service's log volume for the given window. Learns per severity baselines from up to 6 weeks of history and returns per bucket expected bands plus any spike, drop, or silence issues. Synchronous and read only.
 * @summary Scan a service's logs for volume anomalies
 */
export const logsAnomaliesScanCreate = async (
    projectId: string,
    logsAnomalyScanRequestApi: LogsAnomalyScanRequestApi,
    options?: RequestInit
): Promise<LogsAnomalyScanResponseApi> => {
    return apiMutator<LogsAnomalyScanResponseApi>(getLogsAnomaliesScanCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsAnomalyScanRequestApi),
    })
}

export const getLogsAnomaliesSeriesBandsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/anomalies/series_bands/`
}

/**
 * Returns log volume over the requested window for every (namespace, environment, severity) series of one service, with a time-of-week expected band derived from the prior weeks of the volume rollup. The window defaults to the last 7 days and may span at most 7 days. Synchronous and read only.
 * @summary Per-series log volume with expected bands
 */
export const logsAnomaliesSeriesBandsCreate = async (
    projectId: string,
    logsSeriesBandsRequestApi: LogsSeriesBandsRequestApi,
    options?: RequestInit
): Promise<LogsSeriesBandsResponseApi> => {
    return apiMutator<LogsSeriesBandsResponseApi>(getLogsAnomaliesSeriesBandsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsSeriesBandsRequestApi),
    })
}

export const getLogsAttributesRetrieveUrl = (projectId: string, params?: LogsAttributesRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/attributes/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/attributes/`
}

export const logsAttributesRetrieve = async (
    projectId: string,
    params?: LogsAttributesRetrieveParams,
    options?: RequestInit
): Promise<_LogsAttributesResponseApi> => {
    return apiMutator<_LogsAttributesResponseApi>(getLogsAttributesRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsContextCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/context/`
}

export const logsContextCreate = async (
    projectId: string,
    logsContextRequestApi: LogsContextRequestApi,
    options?: RequestInit
): Promise<LogsContextResponseApi> => {
    return apiMutator<LogsContextResponseApi>(getLogsContextCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsContextRequestApi),
    })
}

export const getLogsCountCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/count/`
}

export const logsCountCreate = async (
    projectId: string,
    _logsCountRequestApi: _LogsCountRequestApi,
    options?: RequestInit
): Promise<_LogsCountResponseApi> => {
    return apiMutator<_LogsCountResponseApi>(getLogsCountCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsCountRequestApi),
    })
}

export const getLogsCountRangesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/count-ranges/`
}

export const logsCountRangesCreate = async (
    projectId: string,
    _logsCountRangesRequestApi: _LogsCountRangesRequestApi,
    options?: RequestInit
): Promise<_LogsCountRangesResponseApi> => {
    return apiMutator<_LogsCountRangesResponseApi>(getLogsCountRangesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsCountRangesRequestApi),
    })
}

export const getLogsExplainLogWithAICreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/explainLogWithAI/`
}

/**
 * Explain a log entry using AI.
 *
 * POST /api/environments/:id/logs/explainLogWithAI/
 */
export const logsExplainLogWithAICreate = async (
    projectId: string,
    explainRequestApi: ExplainRequestApi,
    options?: RequestInit
): Promise<ExplainRequestApi> => {
    return apiMutator<ExplainRequestApi>(getLogsExplainLogWithAICreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(explainRequestApi),
    })
}

export const getLogsExportCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/export/`
}

export const logsExportCreate = async (projectId: string, options?: RequestInit): Promise<LogsExportCreate201> => {
    return apiMutator<LogsExportCreate201>(getLogsExportCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getLogsFacetValuesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/facet_values/`
}

export const logsFacetValuesCreate = async (
    projectId: string,
    _logsFacetValuesRequestApi: _LogsFacetValuesRequestApi,
    options?: RequestInit
): Promise<_LogsFacetValuesResponseApi> => {
    return apiMutator<_LogsFacetValuesResponseApi>(getLogsFacetValuesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsFacetValuesRequestApi),
    })
}

export const getLogsGroupByCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/group-by/`
}

export const logsGroupByCreate = async (
    projectId: string,
    _logsGroupByRequestApi: _LogsGroupByRequestApi,
    options?: RequestInit
): Promise<_LogsGroupByResponseApi> => {
    return apiMutator<_LogsGroupByResponseApi>(getLogsGroupByCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsGroupByRequestApi),
    })
}

export const getLogsHasLogsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/has_logs/`
}

export const logsHasLogsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<LogsHasLogsRetrieve200> => {
    return apiMutator<LogsHasLogsRetrieve200>(getLogsHasLogsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getLogsImpactCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/impact/`
}

export const logsImpactCreate = async (
    projectId: string,
    _logsImpactRequestApi: _LogsImpactRequestApi,
    options?: RequestInit
): Promise<_LogsImpactResponseApi> => {
    return apiMutator<_LogsImpactResponseApi>(getLogsImpactCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsImpactRequestApi),
    })
}

export const getLogsMetricRulesListUrl = (projectId: string, params?: LogsMetricRulesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/metric_rules/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/metric_rules/`
}

export const logsMetricRulesList = async (
    projectId: string,
    params?: LogsMetricRulesListParams,
    options?: RequestInit
): Promise<PaginatedLogsMetricRuleListApi> => {
    return apiMutator<PaginatedLogsMetricRuleListApi>(getLogsMetricRulesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsMetricRulesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/metric_rules/`
}

export const logsMetricRulesCreate = async (
    projectId: string,
    logsMetricRuleApi: NonReadonly<LogsMetricRuleApi>,
    options?: RequestInit
): Promise<LogsMetricRuleApi> => {
    return apiMutator<LogsMetricRuleApi>(getLogsMetricRulesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsMetricRuleApi),
    })
}

export const getLogsMetricRulesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/metric_rules/${id}/`
}

export const logsMetricRulesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsMetricRuleApi> => {
    return apiMutator<LogsMetricRuleApi>(getLogsMetricRulesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLogsMetricRulesUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/metric_rules/${id}/`
}

export const logsMetricRulesUpdate = async (
    projectId: string,
    id: string,
    logsMetricRuleApi: NonReadonly<LogsMetricRuleApi>,
    options?: RequestInit
): Promise<LogsMetricRuleApi> => {
    return apiMutator<LogsMetricRuleApi>(getLogsMetricRulesUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsMetricRuleApi),
    })
}

export const getLogsMetricRulesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/metric_rules/${id}/`
}

export const logsMetricRulesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedLogsMetricRuleApi?: NonReadonly<PatchedLogsMetricRuleApi>,
    options?: RequestInit
): Promise<LogsMetricRuleApi> => {
    return apiMutator<LogsMetricRuleApi>(getLogsMetricRulesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLogsMetricRuleApi),
    })
}

export const getLogsMetricRulesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/metric_rules/${id}/`
}

export const logsMetricRulesDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getLogsMetricRulesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLogsNaturalLanguageQueryCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/natural_language_query/`
}

/**
 * Turn a plain-language request into ranked log viewer filter candidates. Nothing is persisted. Only the request text, service names and attribute keys are sent to the models.
 */
export const logsNaturalLanguageQueryCreate = async (
    projectId: string,
    logsNaturalLanguageQueryRequestApi: LogsNaturalLanguageQueryRequestApi,
    options?: RequestInit
): Promise<LogsNaturalLanguageQueryResponseApi> => {
    return apiMutator<LogsNaturalLanguageQueryResponseApi>(getLogsNaturalLanguageQueryCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsNaturalLanguageQueryRequestApi),
    })
}

export const getLogsPatternsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/patterns/`
}

export const logsPatternsCreate = async (
    projectId: string,
    _logsPatternsRequestApi: _LogsPatternsRequestApi,
    options?: RequestInit
): Promise<_LogsPatternsResponseApi> => {
    return apiMutator<_LogsPatternsResponseApi>(getLogsPatternsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsPatternsRequestApi),
    })
}

export const getLogsPatternsDiffCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/patterns_diff/`
}

export const logsPatternsDiffCreate = async (
    projectId: string,
    _logsPatternsDiffRequestApi: _LogsPatternsDiffRequestApi,
    options?: RequestInit
): Promise<_LogsPatternsDiffResponseApi> => {
    return apiMutator<_LogsPatternsDiffResponseApi>(getLogsPatternsDiffCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsPatternsDiffRequestApi),
    })
}

export const getLogsQueryCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/query/`
}

export const logsQueryCreate = async (
    projectId: string,
    _logsQueryRequestApi: _LogsQueryRequestApi,
    options?: RequestInit
): Promise<_LogsQueryResponseApi> => {
    return apiMutator<_LogsQueryResponseApi>(getLogsQueryCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsQueryRequestApi),
    })
}

export const getLogsRetentionRulesListUrl = (projectId: string, params?: LogsRetentionRulesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/retention_rules/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/retention_rules/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesList = async (
    projectId: string,
    params?: LogsRetentionRulesListParams,
    options?: RequestInit
): Promise<PaginatedLogsRetentionRuleListApi> => {
    return apiMutator<PaginatedLogsRetentionRuleListApi>(getLogsRetentionRulesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsRetentionRulesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesCreate = async (
    projectId: string,
    logsRetentionRuleApi: NonReadonly<LogsRetentionRuleApi>,
    options?: RequestInit
): Promise<LogsRetentionRuleApi> => {
    return apiMutator<LogsRetentionRuleApi>(getLogsRetentionRulesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsRetentionRuleApi),
    })
}

export const getLogsRetentionRulesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/${id}/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsRetentionRuleApi> => {
    return apiMutator<LogsRetentionRuleApi>(getLogsRetentionRulesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLogsRetentionRulesUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/${id}/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesUpdate = async (
    projectId: string,
    id: string,
    logsRetentionRuleApi: NonReadonly<LogsRetentionRuleApi>,
    options?: RequestInit
): Promise<LogsRetentionRuleApi> => {
    return apiMutator<LogsRetentionRuleApi>(getLogsRetentionRulesUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsRetentionRuleApi),
    })
}

export const getLogsRetentionRulesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/${id}/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedLogsRetentionRuleApi?: NonReadonly<PatchedLogsRetentionRuleApi>,
    options?: RequestInit
): Promise<LogsRetentionRuleApi> => {
    return apiMutator<LogsRetentionRuleApi>(getLogsRetentionRulesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLogsRetentionRuleApi),
    })
}

export const getLogsRetentionRulesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/${id}/`
}

/**
 * Retention rules for one record kind.
 *
 * `TracingRetentionRuleViewSet` reuses this for span rules, which live in their own model. It
 * swaps the queryset, the serializer and `team_rules`, so every read and write here goes through
 * `team_rules` rather than naming a model.
 */
export const logsRetentionRulesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLogsRetentionRulesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLogsRetentionRulesReorderCreateUrl = (
    projectId: string,
    params?: LogsRetentionRulesReorderCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/retention_rules/reorder/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/retention_rules/reorder/`
}

/**
 * Atomically reassign priorities so the given ID order maps to ascending priorities (0..n-1).
 */
export const logsRetentionRulesReorderCreate = async (
    projectId: string,
    logsRetentionRuleReorderApi: LogsRetentionRuleReorderApi,
    params?: LogsRetentionRulesReorderCreateParams,
    options?: RequestInit
): Promise<PaginatedLogsRetentionRuleListApi> => {
    return apiMutator<PaginatedLogsRetentionRuleListApi>(getLogsRetentionRulesReorderCreateUrl(projectId, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsRetentionRuleReorderApi),
    })
}

export const getLogsRetentionRulesSuggestNameCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/retention_rules/suggest_name/`
}

/**
 * Suggest a human-readable name for a retention rule from its retention tier and filter group. Used by the create form as an auto-suggest; nothing is persisted. Returns an empty name when a suggestion can't be generated.
 */
export const logsRetentionRulesSuggestNameCreate = async (
    projectId: string,
    logsRetentionRuleSuggestNameApi: LogsRetentionRuleSuggestNameApi,
    options?: RequestInit
): Promise<LogsRetentionRuleNameSuggestionApi> => {
    return apiMutator<LogsRetentionRuleNameSuggestionApi>(getLogsRetentionRulesSuggestNameCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsRetentionRuleSuggestNameApi),
    })
}

export const getLogsSamplingRulesListUrl = (projectId: string, params?: LogsSamplingRulesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/sampling_rules/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/sampling_rules/`
}

export const logsSamplingRulesList = async (
    projectId: string,
    params?: LogsSamplingRulesListParams,
    options?: RequestInit
): Promise<PaginatedLogsSamplingRuleListApi> => {
    return apiMutator<PaginatedLogsSamplingRuleListApi>(getLogsSamplingRulesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsSamplingRulesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/`
}

export const logsSamplingRulesCreate = async (
    projectId: string,
    logsSamplingRuleApi: NonReadonly<LogsSamplingRuleApi>,
    options?: RequestInit
): Promise<LogsSamplingRuleApi> => {
    return apiMutator<LogsSamplingRuleApi>(getLogsSamplingRulesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsSamplingRuleApi),
    })
}

export const getLogsSamplingRulesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/${id}/`
}

export const logsSamplingRulesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsSamplingRuleApi> => {
    return apiMutator<LogsSamplingRuleApi>(getLogsSamplingRulesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLogsSamplingRulesUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/${id}/`
}

export const logsSamplingRulesUpdate = async (
    projectId: string,
    id: string,
    logsSamplingRuleApi: NonReadonly<LogsSamplingRuleApi>,
    options?: RequestInit
): Promise<LogsSamplingRuleApi> => {
    return apiMutator<LogsSamplingRuleApi>(getLogsSamplingRulesUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsSamplingRuleApi),
    })
}

export const getLogsSamplingRulesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/${id}/`
}

export const logsSamplingRulesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedLogsSamplingRuleApi?: NonReadonly<PatchedLogsSamplingRuleApi>,
    options?: RequestInit
): Promise<LogsSamplingRuleApi> => {
    return apiMutator<LogsSamplingRuleApi>(getLogsSamplingRulesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLogsSamplingRuleApi),
    })
}

export const getLogsSamplingRulesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/${id}/`
}

export const logsSamplingRulesDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getLogsSamplingRulesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLogsSamplingRulesSimulateCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/logs/sampling_rules/${id}/simulate/`
}

/**
 * Dry-run estimate for how much volume this rule would remove (placeholder response until CH-backed simulation is wired).
 */
export const logsSamplingRulesSimulateCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LogsSamplingRuleSimulateResponseApi> => {
    return apiMutator<LogsSamplingRuleSimulateResponseApi>(getLogsSamplingRulesSimulateCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getLogsSamplingRulesReorderCreateUrl = (
    projectId: string,
    params?: LogsSamplingRulesReorderCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/sampling_rules/reorder/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/sampling_rules/reorder/`
}

/**
 * Atomically reassign priorities so the given ID order maps to ascending priorities (0..n-1). Log and span rules have separate orders; the `source` query parameter picks which one.
 */
export const logsSamplingRulesReorderCreate = async (
    projectId: string,
    logsSamplingRuleReorderApi: LogsSamplingRuleReorderApi,
    params?: LogsSamplingRulesReorderCreateParams,
    options?: RequestInit
): Promise<PaginatedLogsSamplingRuleListApi> => {
    return apiMutator<PaginatedLogsSamplingRuleListApi>(getLogsSamplingRulesReorderCreateUrl(projectId, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsSamplingRuleReorderApi),
    })
}

export const getLogsServicesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/services/`
}

export const logsServicesCreate = async (
    projectId: string,
    _logsServicesRequestApi: _LogsServicesRequestApi,
    options?: RequestInit
): Promise<_LogsServicesResponseApi> => {
    return apiMutator<_LogsServicesResponseApi>(getLogsServicesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsServicesRequestApi),
    })
}

export const getLogsSigningSecretRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/signing_secret/`
}

/**
 * The secret that servers use to sign log requests for this project.
 */
export const logsSigningSecretRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<LogsSigningSecretApi> => {
    return apiMutator<LogsSigningSecretApi>(getLogsSigningSecretRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getLogsSigningSecretExpirePreviousCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/signing_secret/expire_previous/`
}

/**
 * End the grace period now, so the previous secret stops being valid immediately. Use it when the replaced secret may be compromised, or once every server uses the new one.
 */
export const logsSigningSecretExpirePreviousCreate = async (
    projectId: string,
    options?: RequestInit
): Promise<LogsSigningSecretApi> => {
    return apiMutator<LogsSigningSecretApi>(getLogsSigningSecretExpirePreviousCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getLogsSigningSecretRotateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/signing_secret/rotate/`
}

/**
 * Generate a new signing secret. The previous secret stays valid for 48 hours, then expires.
 */
export const logsSigningSecretRotateCreate = async (
    projectId: string,
    options?: RequestInit
): Promise<LogsSigningSecretApi> => {
    return apiMutator<LogsSigningSecretApi>(getLogsSigningSecretRotateCreateUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getLogsSparklineCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/sparkline/`
}

export const logsSparklineCreate = async (
    projectId: string,
    _logsSparklineRequestApi: _LogsSparklineRequestApi,
    options?: RequestInit
): Promise<_LogsSparklineBucketApi[]> => {
    return apiMutator<_LogsSparklineBucketApi[]>(getLogsSparklineCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(_logsSparklineRequestApi),
    })
}

export const getLogsValuesRetrieveUrl = (projectId: string, params: LogsValuesRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/values/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/values/`
}

export const logsValuesRetrieve = async (
    projectId: string,
    params: LogsValuesRetrieveParams,
    options?: RequestInit
): Promise<_LogsValuesResponseApi> => {
    return apiMutator<_LogsValuesResponseApi>(getLogsValuesRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsViewsListUrl = (projectId: string, params?: LogsViewsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/logs/views/?${stringifiedParams}`
        : `/api/projects/${projectId}/logs/views/`
}

export const logsViewsList = async (
    projectId: string,
    params?: LogsViewsListParams,
    options?: RequestInit
): Promise<PaginatedLogsViewListApi> => {
    return apiMutator<PaginatedLogsViewListApi>(getLogsViewsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLogsViewsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/logs/views/`
}

export const logsViewsCreate = async (
    projectId: string,
    logsViewApi: NonReadonly<LogsViewApi>,
    options?: RequestInit
): Promise<LogsViewApi> => {
    return apiMutator<LogsViewApi>(getLogsViewsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsViewApi),
    })
}

export const getLogsViewsRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/logs/views/${shortId}/`
}

export const logsViewsRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<LogsViewApi> => {
    return apiMutator<LogsViewApi>(getLogsViewsRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getLogsViewsUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/logs/views/${shortId}/`
}

export const logsViewsUpdate = async (
    projectId: string,
    shortId: string,
    logsViewApi: NonReadonly<LogsViewApi>,
    options?: RequestInit
): Promise<LogsViewApi> => {
    return apiMutator<LogsViewApi>(getLogsViewsUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(logsViewApi),
    })
}

export const getLogsViewsPartialUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/logs/views/${shortId}/`
}

export const logsViewsPartialUpdate = async (
    projectId: string,
    shortId: string,
    patchedLogsViewApi?: NonReadonly<PatchedLogsViewApi>,
    options?: RequestInit
): Promise<LogsViewApi> => {
    return apiMutator<LogsViewApi>(getLogsViewsPartialUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLogsViewApi),
    })
}

export const getLogsViewsDestroyUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/logs/views/${shortId}/`
}

export const logsViewsDestroy = async (projectId: string, shortId: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getLogsViewsDestroyUrl(projectId, shortId), {
        ...options,
        method: 'DELETE',
    })
}

export const getTasksRunsLogsRetrieveUrl = (
    projectId: string,
    taskId: string,
    id: string,
    params?: TasksRunsLogsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/tasks/${taskId}/runs/${id}/logs/?${stringifiedParams}`
        : `/api/projects/${projectId}/tasks/${taskId}/runs/${id}/logs/`
}

/**
 * Fetch the logs for a task run as JSONL. If the run resumes from another (state.resume_from_run_id), each ancestor's log is concatenated first (oldest ancestor → ... → this run) so resume consumers see a single continuous history. A resumed Pi run includes the earlier runs of its task session the same way, each preceded by a pi_run_started entry that names its run. For a live presence-gated run, the request marks the stream as watched before it reads the log, so events after the snapshot reach the live stream. Pass tail_bytes to read only the latest turns first, add before to page back through older turns, or add start to read every entry after the ones a client holds. X-Log-Origin names the first run of the chain: indexes from responses with different origins do not match. A Pi run returns its full log without the X-Log headers. Pass view=thread to drop the duplicate tool response copy that a rendered conversation does not use. Pass scope=run to read only this run's own log.
 * @summary Get task run logs
 */
export const tasksRunsLogsRetrieve = async (
    projectId: string,
    taskId: string,
    id: string,
    params?: TasksRunsLogsRetrieveParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getTasksRunsLogsRetrieveUrl(projectId, taskId, id, params), {
        ...options,
        method: 'GET',
    })
}
