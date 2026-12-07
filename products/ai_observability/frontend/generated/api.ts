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
    AiObservabilityErrorsFirstSeenCreateParams,
    AiObservabilityErrorsListParams,
    AiObservabilityErrorsNewCountRetrieveParams,
    AiObservabilityErrorsRetrieveParams,
    AiObservabilityInstrumentationChecklistRetrieveParams,
    AiObservabilityOfflineExperimentsItemsDestroyParams,
    AiObservabilityOfflineExperimentsItemsListParams,
    AiObservabilityOfflineExperimentsItemsPayloadDestroyParams,
    AiObservabilityOfflineExperimentsItemsResultsListParams,
    AiObservabilityOfflineExperimentsListParams,
    AiObservabilityOfflineExperimentsResultCellsRetrieveParams,
    AiObservabilityOfflineExperimentsResultsDestroyParams,
    AiObservabilityOfflineExperimentsResultsPayloadDestroyParams,
    AiObservabilityOfflineExperimentsScorerSummariesListParams,
    AiObservabilityOfflineScorersHistoryListParams,
    AiObservabilityPeopleListParams,
    AiObservabilityPeopleNewCountRetrieveParams,
    AiObservabilityPeopleRetrieveParams,
    AiObservabilitySessionsListParams,
    AiObservabilitySessionsRetrieveParams,
    AiObservabilitySessionsTurnsRetrieveParams,
    AiObservabilityToolsListParams,
    AiObservabilityToolsRetrieveParams,
    AiObservabilityToolsTraceCallsCreateParams,
    AiObservabilityToolsTraceSharesCreateParams,
    AiObservabilityTracesClustersRetrieveParams,
    AiObservabilityTracesDistributedTracesRetrieveParams,
    AiObservabilityTracesExportsContentRetrieveParams,
    AiObservabilityTracesFeedbackRetrieveParams,
    AiObservabilityTracesListParams,
    AiObservabilityTracesMetricsListParams,
    AiObservabilityTracesNodesDatasetItemRetrieveParams,
    AiObservabilityTracesNodesParserTestCreateParams,
    AiObservabilityTracesNodesRawRetrieveParams,
    AiObservabilityTracesNodesRetrieveParams,
    AiObservabilityTracesPullRequestRetrieveParams,
    AiObservabilityTracesRetrieveParams,
    AiObservabilityTracesSearchRetrieveParams,
    AiObservabilityTracesSummaryCreateParams,
    BatchCheckRequestApi,
    BatchCheckResponseApi,
    ClusteringConfigApi,
    ClusteringConfigSetEnabledApi,
    ClusteringConfigSetEventFiltersApi,
    ClusteringJobApi,
    ClusteringRunRequestApi,
    CompositeValidationApi,
    CompositeValidationResponseApi,
    DatasetCreateApi,
    DatasetExportCreateApi,
    DatasetExportReadApi,
    DatasetExtendRetentionApi,
    DatasetItemArchiveApi,
    DatasetItemCreateApi,
    DatasetItemReadApi,
    DatasetItemRestoreApi,
    DatasetItemsListParams,
    DatasetItemsPartialUpdateBody,
    DatasetItemsRetrieveParams,
    DatasetItemsVersionsListParams,
    DatasetReadApi,
    DatasetRetentionEntryApi,
    DatasetRetentionReadApi,
    DatasetsListParams,
    DatasetsRetentionRetrieveParams,
    DatasetsRevisionsListParams,
    ErrorFirstSeenListApi,
    ErrorFirstSeenRequestApi,
    ErrorGroupDetailApi,
    ErrorListApi,
    ErrorNewCountApi,
    EvalSuggestionAcceptApi,
    EvalSuggestionApi,
    EvalSuggestionDismissApi,
    EvalSuggestionEstimateApi,
    EvalSuggestionListApi,
    EvalSuggestionSettingsApi,
    EvaluationApi,
    EvaluationBackfillApi,
    EvaluationBackfillEstimateApi,
    EvaluationBackfillRequestApi,
    EvaluationConfigApi,
    EvaluationConfigSetActiveKeyRequestApi,
    EvaluationDirectoryApi,
    EvaluationReportApi,
    EvaluationReportGenerateResponseApi,
    EvaluationReportUpdateApi,
    EvaluationRunRequestApi,
    EvaluationRunResponseApi,
    EvaluationRunsApi,
    EvaluationSampleTrafficRequestApi,
    EvaluationSampleTrafficResponseApi,
    EvaluationTestOnSampleRequestApi,
    EvaluationsBackfillsListParams,
    EvaluationsListParams,
    EvaluationsOverviewApi,
    EvaluationsOverviewRetrieveParams,
    EvaluationsRunsRetrieveParams,
    EvaluationsScoreDistributionRetrieveParams,
    ExperimentReceiptApi,
    ExperimentScorePreviewApi,
    ExperimentSubmissionApi,
    InstrumentationCheckActionApi,
    InstrumentationChecklistApi,
    LLMModelsListResponseApi,
    LLMPromptApi,
    LLMPromptDuplicateApi,
    LLMPromptLabelApi,
    LLMPromptPublicApi,
    LLMPromptResolveResponseApi,
    LLMPromptSetLabelApi,
    LLMProviderKeyApi,
    LLMProxyModelInfoApi,
    LatestClusterRunApi,
    LlmAnalyticsClusteringJobsListParams,
    LlmAnalyticsClusteringJobsRunFocusRetrieveParams,
    LlmAnalyticsEvaluationReportsListParams,
    LlmAnalyticsEvaluationReportsRunsListParams,
    LlmAnalyticsModelsRetrieveParams,
    LlmAnalyticsParserRecipesListParams,
    LlmAnalyticsPersonalSpendListParams,
    LlmAnalyticsProviderKeyValidationsCreate200,
    LlmAnalyticsProviderKeysListParams,
    LlmAnalyticsReviewQueueItemsListParams,
    LlmAnalyticsReviewQueuesListParams,
    LlmAnalyticsScoreDefinitionsListParams,
    LlmAnalyticsScoreDefinitionsVersionsListParams,
    LlmAnalyticsTraceReviewsListParams,
    LlmAnalyticsTranslateCreate200,
    LlmPromptsListParams,
    LlmPromptsNameRetrieveParams,
    LlmPromptsResolveNameRetrieveParams,
    OfflineExperimentPageApi,
    OfflineExperimentReadApi,
    OfflineHistoryPageApi,
    OfflineItemPageApi,
    OfflineItemPayloadReadApi,
    OfflineItemReadApi,
    OfflineResultCellsApi,
    OfflineResultPageApi,
    OfflineResultPayloadReadApi,
    OfflineRevisionApi,
    OfflineSummaryPageApi,
    PaginatedClusteringJobListApi,
    PaginatedDatasetItemReadListApi,
    PaginatedDatasetReadListApi,
    PaginatedDatasetRevisionReadListApi,
    PaginatedEvaluationBackfillListApi,
    PaginatedEvaluationListApi,
    PaginatedEvaluationReportListApi,
    PaginatedEvaluationReportRunListApi,
    PaginatedLLMPromptListListApi,
    PaginatedLLMProviderKeyListApi,
    PaginatedParserRecipeListApi,
    PaginatedReviewQueueItemListApi,
    PaginatedReviewQueueListApi,
    PaginatedScoreDefinitionListApi,
    PaginatedTraceReviewListApi,
    ParserRecipeApi,
    PatchedClusteringJobApi,
    PatchedDatasetUpdateApi,
    PatchedEvalSuggestionSettingsApi,
    PatchedEvaluationApi,
    PatchedEvaluationDirectoryApi,
    PatchedEvaluationReportUpdateApi,
    PatchedLLMPromptPublishApi,
    PatchedLLMProviderKeyApi,
    PatchedOfflineExperimentMetadataApi,
    PatchedOfflineItemPayloadUpdateApi,
    PatchedOfflineItemUpdateApi,
    PatchedOfflineResultPayloadUpdateApi,
    PatchedOfflineResultUpdateApi,
    PatchedParserRecipeApi,
    PatchedReviewQueueItemUpdateApi,
    PatchedReviewQueueUpdateApi,
    PatchedScoreDefinitionMetadataApi,
    PatchedTraceReviewUpdateApi,
    PatternRunFocusApi,
    PeopleFirstSeenRequestApi,
    PeopleNewCountApi,
    PersonFirstSeenListApi,
    PersonListApi,
    PersonListItemApi,
    PersonalSpendAnalysisResponseApi,
    ProviderKeyDependentConfigsApi,
    ReviewQueueApi,
    ReviewQueueCreateApi,
    ReviewQueueItemApi,
    ReviewQueueItemCreateApi,
    ScoreDefinitionApi,
    ScoreDefinitionCreateApi,
    ScoreDefinitionNewVersionApi,
    ScoreDefinitionVersionApi,
    ScoreDefinitionVersionPageApi,
    ScoreHistogramApi,
    SessionListApi,
    SessionListItemApi,
    SessionPageRequestApi,
    SessionPeopleListApi,
    SessionPreviewListApi,
    SessionTurnPageApi,
    SummarizeRequestApi,
    SummarizeResponseApi,
    TestHogRequestApi,
    TestHogResponseApi,
    TextReprRequestApi,
    TextReprResponseApi,
    ToolGroupDetailApi,
    ToolListApi,
    ToolTraceCallListApi,
    ToolTraceCallsRequestApi,
    ToolTraceShareListApi,
    ToolTraceSharesRequestApi,
    TraceApi,
    TraceAvailabilityApi,
    TraceAvailabilityRequestApi,
    TraceClustersApi,
    TraceDistributedTracesApi,
    TraceEvaluationResultsApi,
    TraceExportApi,
    TraceExportCreateApi,
    TraceExportFileApi,
    TraceFeedbackApi,
    TraceListApi,
    TraceMetricsApi,
    TraceNodeDatasetItemApi,
    TraceNodeDetailApi,
    TraceNodeParserTestApi,
    TraceNodeParserTestRequestApi,
    TraceNodeRawApi,
    TracePageRequestApi,
    TracePageWithBoundsRequestApi,
    TracePeopleListApi,
    TracePreviewListApi,
    TracePullRequestLookupApi,
    TraceReviewApi,
    TraceReviewCreateApi,
    TraceReviewStatusApi,
    TraceSearchResultsApi,
    TraceSentimentListApi,
    TraceSummaryApi,
    TraceSummaryRequestApi,
    TraceTurnListApi,
    TraceTurnsRequestApi,
    TranslateRequestApi,
    UploadReceiptApi,
    UploadSubmissionApi,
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

export const getLlmAnalyticsPersonalSpendListUrl = (params: LlmAnalyticsPersonalSpendListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/llm_analytics/@me/spend/?${stringifiedParams}`
        : `/api/llm_analytics/@me/spend/`
}

/**
 * Return a structured personal LLM spend analysis for the requesting user. Pass `date_from` / `date_to` (absolute like `2026-04-23` or relative like `-7d`) to bound the window — defaults to the last 30 days, max 90 days. The `product=<ai_product>` query param is required and scopes the tool / model / day / trace breakdowns to a single product; supported values: posthog_code. `by_product` is always returned for cross-product visibility. `by_day` returns a day-ascending spend series for the scoped product. Pass `bucket_minutes` (5, 15, 30, or 60; the window may span at most 600 buckets) to additionally get `by_bucket`, a time-ascending series with per-bucket cost split into uncached input / output / cache read / cache creation components. Use `refresh=true` to bypass the 5-minute response cache.
 */
export const llmAnalyticsPersonalSpendList = async (
    params: LlmAnalyticsPersonalSpendListParams,
    options?: RequestInit
): Promise<PersonalSpendAnalysisResponseApi[]> => {
    return apiMutator<PersonalSpendAnalysisResponseApi[]>(getLlmAnalyticsPersonalSpendListUrl(params), {
        ...options,
        method: 'GET',
    })
}

export const getAiBlobV1Sha256RetrieveUrl = (projectId: string, hash: string) => {
    return `/api/projects/${projectId}/ai_blob/v1/sha256/${hash}/`
}

/**
 * Returns the bytes of an AI blob stored for this project. Events reference a blob with a pointer in the form `phaiblob://v1/sha256/<hash>`. Replace the pointer with the path `v1/sha256/<hash>` under this endpoint to fetch it. Any query string on the pointer, such as `?mime=...&size=...`, is ignored. A blob never changes, so clients can cache it by hash. The `Range` header is supported for a single byte range.
 */
export const aiBlobV1Sha256Retrieve = async (projectId: string, hash: string, options?: RequestInit): Promise<Blob> => {
    return apiMutator<Blob>(getAiBlobV1Sha256RetrieveUrl(projectId, hash), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityClusterRunsLatestRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/cluster_runs/latest/`
}

/**
 * The newest scheduled run of the project's preferred enabled traces clustering job, with its largest
 * clusters, or why there is none.
 */
export const aiObservabilityClusterRunsLatestRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<LatestClusterRunApi> => {
    return apiMutator<LatestClusterRunApi>(getAiObservabilityClusterRunsLatestRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityErrorsListUrl = (projectId: string, params?: AiObservabilityErrorsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/errors/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/errors/`
}

/**
 * The errors of the project's AI events in a date range, grouped by normalized message, a page at a time.
 * Each error says how it moved from the period of the same length before the range.
 */
export const aiObservabilityErrorsList = async (
    projectId: string,
    params?: AiObservabilityErrorsListParams,
    options?: RequestInit
): Promise<ErrorListApi> => {
    return apiMutator<ErrorListApi>(getAiObservabilityErrorsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityErrorsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityErrorsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/errors/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/errors/${id}/`
}

/**
 * One error over a date range, as the errors list shows it, with its occurrences in the period before the
 * range. Send the filters of the list it came from, so the two agree.
 */
export const aiObservabilityErrorsRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityErrorsRetrieveParams,
    options?: RequestInit
): Promise<ErrorGroupDetailApi> => {
    return apiMutator<ErrorGroupDetailApi>(getAiObservabilityErrorsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityErrorsFirstSeenCreateUrl = (
    projectId: string,
    params?: AiObservabilityErrorsFirstSeenCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/errors/first_seen/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/errors/first_seen/`
}

/**
 * A read that writes nothing: when each error first occurred, checked from 30 days before the date range to
 * its end. It takes the keys in the body because a page of them does not fit in a query string. Send the date
 * range and the test account switch of the list the keys came from. The check ignores the list's other
 * filters.
 */
export const aiObservabilityErrorsFirstSeenCreate = async (
    projectId: string,
    errorFirstSeenRequestApi: ErrorFirstSeenRequestApi,
    params?: AiObservabilityErrorsFirstSeenCreateParams,
    options?: RequestInit
): Promise<ErrorFirstSeenListApi> => {
    return apiMutator<ErrorFirstSeenListApi>(getAiObservabilityErrorsFirstSeenCreateUrl(projectId, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(errorFirstSeenRequestApi),
    })
}

export const getAiObservabilityErrorsNewCountRetrieveUrl = (
    projectId: string,
    params?: AiObservabilityErrorsNewCountRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/errors/new_count/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/errors/new_count/`
}

/**
 * How many errors of the errors list are new to the date range: they occurred in it and not in the 30 days
 * before it. Send the filters and search of the list, so the two agree.
 */
export const aiObservabilityErrorsNewCountRetrieve = async (
    projectId: string,
    params?: AiObservabilityErrorsNewCountRetrieveParams,
    options?: RequestInit
): Promise<ErrorNewCountApi> => {
    return apiMutator<ErrorNewCountApi>(getAiObservabilityErrorsNewCountRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityInstrumentationChecklistRetrieveUrl = (
    projectId: string,
    params?: AiObservabilityInstrumentationChecklistRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/instrumentation_checklist/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/instrumentation_checklist/`
}

/**
 * Grade every instrumentation check for this project.
 */
export const aiObservabilityInstrumentationChecklistRetrieve = async (
    projectId: string,
    params?: AiObservabilityInstrumentationChecklistRetrieveParams,
    options?: RequestInit
): Promise<InstrumentationChecklistApi> => {
    return apiMutator<InstrumentationChecklistApi>(
        getAiObservabilityInstrumentationChecklistRetrieveUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityInstrumentationChecklistDismissCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/instrumentation_checklist/dismiss/`
}

/**
 * Mark a check as not applicable to this project.
 */
export const aiObservabilityInstrumentationChecklistDismissCreate = async (
    projectId: string,
    instrumentationCheckActionApi: InstrumentationCheckActionApi,
    options?: RequestInit
): Promise<InstrumentationChecklistApi> => {
    return apiMutator<InstrumentationChecklistApi>(
        getAiObservabilityInstrumentationChecklistDismissCreateUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(instrumentationCheckActionApi),
        }
    )
}

export const getAiObservabilityInstrumentationChecklistRestoreCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/instrumentation_checklist/restore/`
}

/**
 * Bring a dismissed check back into grading.
 */
export const aiObservabilityInstrumentationChecklistRestoreCreate = async (
    projectId: string,
    instrumentationCheckActionApi: InstrumentationCheckActionApi,
    options?: RequestInit
): Promise<InstrumentationChecklistApi> => {
    return apiMutator<InstrumentationChecklistApi>(
        getAiObservabilityInstrumentationChecklistRestoreCreateUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(instrumentationCheckActionApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsListUrl = (
    projectId: string,
    params?: AiObservabilityOfflineExperimentsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/`
}

export const aiObservabilityOfflineExperimentsList = async (
    projectId: string,
    params?: AiObservabilityOfflineExperimentsListParams,
    options?: RequestInit
): Promise<OfflineExperimentPageApi> => {
    return apiMutator<OfflineExperimentPageApi>(getAiObservabilityOfflineExperimentsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityOfflineExperimentsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/`
}

export const aiObservabilityOfflineExperimentsCreate = async (
    projectId: string,
    experimentSubmissionApi: ExperimentSubmissionApi,
    options?: RequestInit
): Promise<ExperimentReceiptApi> => {
    return apiMutator<ExperimentReceiptApi>(getAiObservabilityOfflineExperimentsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(experimentSubmissionApi),
    })
}

export const getAiObservabilityOfflineExperimentsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/`
}

export const aiObservabilityOfflineExperimentsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<OfflineExperimentReadApi> => {
    return apiMutator<OfflineExperimentReadApi>(getAiObservabilityOfflineExperimentsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityOfflineExperimentsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/`
}

export const aiObservabilityOfflineExperimentsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedOfflineExperimentMetadataApi?: PatchedOfflineExperimentMetadataApi,
    options?: RequestInit
): Promise<OfflineExperimentReadApi> => {
    return apiMutator<OfflineExperimentReadApi>(getAiObservabilityOfflineExperimentsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedOfflineExperimentMetadataApi),
    })
}

export const getAiObservabilityOfflineExperimentsCompleteCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/complete/`
}

export const aiObservabilityOfflineExperimentsCompleteCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ExperimentReceiptApi> => {
    return apiMutator<ExperimentReceiptApi>(getAiObservabilityOfflineExperimentsCompleteCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getAiObservabilityOfflineExperimentsFailCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/fail/`
}

export const aiObservabilityOfflineExperimentsFailCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ExperimentReceiptApi> => {
    return apiMutator<ExperimentReceiptApi>(getAiObservabilityOfflineExperimentsFailCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getAiObservabilityOfflineExperimentsItemsListUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineExperimentsItemsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/`
}

export const aiObservabilityOfflineExperimentsItemsList = async (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineExperimentsItemsListParams,
    options?: RequestInit
): Promise<OfflineItemPageApi> => {
    return apiMutator<OfflineItemPageApi>(getAiObservabilityOfflineExperimentsItemsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityOfflineExperimentsItemsRetrieveUrl = (projectId: string, id: string, itemId: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/`
}

export const aiObservabilityOfflineExperimentsItemsRetrieve = async (
    projectId: string,
    id: string,
    itemId: string,
    options?: RequestInit
): Promise<OfflineItemReadApi> => {
    return apiMutator<OfflineItemReadApi>(getAiObservabilityOfflineExperimentsItemsRetrieveUrl(projectId, id, itemId), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityOfflineExperimentsItemsPartialUpdateUrl = (
    projectId: string,
    id: string,
    itemId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/`
}

export const aiObservabilityOfflineExperimentsItemsPartialUpdate = async (
    projectId: string,
    id: string,
    itemId: string,
    patchedOfflineItemUpdateApi: PatchedOfflineItemUpdateApi,
    options?: RequestInit
): Promise<OfflineRevisionApi> => {
    return apiMutator<OfflineRevisionApi>(
        getAiObservabilityOfflineExperimentsItemsPartialUpdateUrl(projectId, id, itemId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedOfflineItemUpdateApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsItemsDestroyUrl = (
    projectId: string,
    id: string,
    itemId: string,
    params: AiObservabilityOfflineExperimentsItemsDestroyParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/`
}

export const aiObservabilityOfflineExperimentsItemsDestroy = async (
    projectId: string,
    id: string,
    itemId: string,
    params: AiObservabilityOfflineExperimentsItemsDestroyParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getAiObservabilityOfflineExperimentsItemsDestroyUrl(projectId, id, itemId, params), {
        ...options,
        method: 'DELETE',
    })
}

export const getAiObservabilityOfflineExperimentsItemsPayloadRetrieveUrl = (
    projectId: string,
    id: string,
    itemId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/payload/`
}

export const aiObservabilityOfflineExperimentsItemsPayloadRetrieve = async (
    projectId: string,
    id: string,
    itemId: string,
    options?: RequestInit
): Promise<OfflineItemPayloadReadApi> => {
    return apiMutator<OfflineItemPayloadReadApi>(
        getAiObservabilityOfflineExperimentsItemsPayloadRetrieveUrl(projectId, id, itemId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityOfflineExperimentsItemsPayloadPartialUpdateUrl = (
    projectId: string,
    id: string,
    itemId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/payload/`
}

export const aiObservabilityOfflineExperimentsItemsPayloadPartialUpdate = async (
    projectId: string,
    id: string,
    itemId: string,
    patchedOfflineItemPayloadUpdateApi: PatchedOfflineItemPayloadUpdateApi,
    options?: RequestInit
): Promise<OfflineRevisionApi> => {
    return apiMutator<OfflineRevisionApi>(
        getAiObservabilityOfflineExperimentsItemsPayloadPartialUpdateUrl(projectId, id, itemId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedOfflineItemPayloadUpdateApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsItemsPayloadDestroyUrl = (
    projectId: string,
    id: string,
    itemId: string,
    params: AiObservabilityOfflineExperimentsItemsPayloadDestroyParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/payload/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/payload/`
}

export const aiObservabilityOfflineExperimentsItemsPayloadDestroy = async (
    projectId: string,
    id: string,
    itemId: string,
    params: AiObservabilityOfflineExperimentsItemsPayloadDestroyParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getAiObservabilityOfflineExperimentsItemsPayloadDestroyUrl(projectId, id, itemId, params), {
        ...options,
        method: 'DELETE',
    })
}

export const getAiObservabilityOfflineExperimentsItemsResultsListUrl = (
    projectId: string,
    id: string,
    itemId: string,
    params?: AiObservabilityOfflineExperimentsItemsResultsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/results/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/items/${itemId}/results/`
}

export const aiObservabilityOfflineExperimentsItemsResultsList = async (
    projectId: string,
    id: string,
    itemId: string,
    params?: AiObservabilityOfflineExperimentsItemsResultsListParams,
    options?: RequestInit
): Promise<OfflineResultPageApi> => {
    return apiMutator<OfflineResultPageApi>(
        getAiObservabilityOfflineExperimentsItemsResultsListUrl(projectId, id, itemId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityOfflineExperimentsResultCellsRetrieveUrl = (
    projectId: string,
    id: string,
    params: AiObservabilityOfflineExperimentsResultCellsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/result_cells/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/result_cells/`
}

export const aiObservabilityOfflineExperimentsResultCellsRetrieve = async (
    projectId: string,
    id: string,
    params: AiObservabilityOfflineExperimentsResultCellsRetrieveParams,
    options?: RequestInit
): Promise<OfflineResultCellsApi> => {
    return apiMutator<OfflineResultCellsApi>(
        getAiObservabilityOfflineExperimentsResultCellsRetrieveUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityOfflineExperimentsResultsPartialUpdateUrl = (
    projectId: string,
    id: string,
    resultId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/`
}

export const aiObservabilityOfflineExperimentsResultsPartialUpdate = async (
    projectId: string,
    id: string,
    resultId: string,
    patchedOfflineResultUpdateApi: PatchedOfflineResultUpdateApi,
    options?: RequestInit
): Promise<OfflineRevisionApi> => {
    return apiMutator<OfflineRevisionApi>(
        getAiObservabilityOfflineExperimentsResultsPartialUpdateUrl(projectId, id, resultId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedOfflineResultUpdateApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsResultsDestroyUrl = (
    projectId: string,
    id: string,
    resultId: string,
    params: AiObservabilityOfflineExperimentsResultsDestroyParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/`
}

export const aiObservabilityOfflineExperimentsResultsDestroy = async (
    projectId: string,
    id: string,
    resultId: string,
    params: AiObservabilityOfflineExperimentsResultsDestroyParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getAiObservabilityOfflineExperimentsResultsDestroyUrl(projectId, id, resultId, params), {
        ...options,
        method: 'DELETE',
    })
}

export const getAiObservabilityOfflineExperimentsResultsPayloadRetrieveUrl = (
    projectId: string,
    id: string,
    resultId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/payload/`
}

export const aiObservabilityOfflineExperimentsResultsPayloadRetrieve = async (
    projectId: string,
    id: string,
    resultId: string,
    options?: RequestInit
): Promise<OfflineResultPayloadReadApi> => {
    return apiMutator<OfflineResultPayloadReadApi>(
        getAiObservabilityOfflineExperimentsResultsPayloadRetrieveUrl(projectId, id, resultId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityOfflineExperimentsResultsPayloadPartialUpdateUrl = (
    projectId: string,
    id: string,
    resultId: string
) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/payload/`
}

export const aiObservabilityOfflineExperimentsResultsPayloadPartialUpdate = async (
    projectId: string,
    id: string,
    resultId: string,
    patchedOfflineResultPayloadUpdateApi: PatchedOfflineResultPayloadUpdateApi,
    options?: RequestInit
): Promise<OfflineRevisionApi> => {
    return apiMutator<OfflineRevisionApi>(
        getAiObservabilityOfflineExperimentsResultsPayloadPartialUpdateUrl(projectId, id, resultId),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedOfflineResultPayloadUpdateApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsResultsPayloadDestroyUrl = (
    projectId: string,
    id: string,
    resultId: string,
    params: AiObservabilityOfflineExperimentsResultsPayloadDestroyParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/payload/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/results/${resultId}/payload/`
}

export const aiObservabilityOfflineExperimentsResultsPayloadDestroy = async (
    projectId: string,
    id: string,
    resultId: string,
    params: AiObservabilityOfflineExperimentsResultsPayloadDestroyParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(
        getAiObservabilityOfflineExperimentsResultsPayloadDestroyUrl(projectId, id, resultId, params),
        {
            ...options,
            method: 'DELETE',
        }
    )
}

export const getAiObservabilityOfflineExperimentsScorePreviewsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/score_previews/`
}

export const aiObservabilityOfflineExperimentsScorePreviewsCreate = async (
    projectId: string,
    id: string,
    compositeValidationApi: CompositeValidationApi,
    options?: RequestInit
): Promise<ExperimentScorePreviewApi> => {
    return apiMutator<ExperimentScorePreviewApi>(
        getAiObservabilityOfflineExperimentsScorePreviewsCreateUrl(projectId, id),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(compositeValidationApi),
        }
    )
}

export const getAiObservabilityOfflineExperimentsScorerSummariesListUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineExperimentsScorerSummariesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/scorer_summaries/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/scorer_summaries/`
}

export const aiObservabilityOfflineExperimentsScorerSummariesList = async (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineExperimentsScorerSummariesListParams,
    options?: RequestInit
): Promise<OfflineSummaryPageApi> => {
    return apiMutator<OfflineSummaryPageApi>(
        getAiObservabilityOfflineExperimentsScorerSummariesListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityOfflineExperimentsUploadCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/offline_experiments/${id}/upload/`
}

export const aiObservabilityOfflineExperimentsUploadCreate = async (
    projectId: string,
    id: string,
    uploadSubmissionApi: UploadSubmissionApi,
    options?: RequestInit
): Promise<UploadReceiptApi> => {
    return apiMutator<UploadReceiptApi>(getAiObservabilityOfflineExperimentsUploadCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(uploadSubmissionApi),
    })
}

export const getAiObservabilityOfflineScorersHistoryListUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineScorersHistoryListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/offline_scorers/${id}/history/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/offline_scorers/${id}/history/`
}

export const aiObservabilityOfflineScorersHistoryList = async (
    projectId: string,
    id: string,
    params?: AiObservabilityOfflineScorersHistoryListParams,
    options?: RequestInit
): Promise<OfflineHistoryPageApi> => {
    return apiMutator<OfflineHistoryPageApi>(getAiObservabilityOfflineScorersHistoryListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityPeopleListUrl = (projectId: string, params?: AiObservabilityPeopleListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/people/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/people/`
}

/**
 * The people with AI events in a date range, a page at a time, with how many of them are new and how many
 * are anonymous. Labels use the project's display name properties.
 */
export const aiObservabilityPeopleList = async (
    projectId: string,
    params?: AiObservabilityPeopleListParams,
    options?: RequestInit
): Promise<PersonListApi> => {
    return apiMutator<PersonListApi>(getAiObservabilityPeopleListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityPeopleRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityPeopleRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/people/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/people/${id}/`
}

/**
 * One person's row in a date range, as the people list shows it, whether or not they are anonymous.
 */
export const aiObservabilityPeopleRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityPeopleRetrieveParams,
    options?: RequestInit
): Promise<PersonListItemApi> => {
    return apiMutator<PersonListItemApi>(getAiObservabilityPeopleRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityPeopleFirstSeenCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/people/first_seen/`
}

/**
 * When each person on a page was first seen, from the lookback bound to the end of the date range. A read,
 * sent as a POST because a page of ids may not fit in a query string.
 */
export const aiObservabilityPeopleFirstSeenCreate = async (
    projectId: string,
    peopleFirstSeenRequestApi: PeopleFirstSeenRequestApi,
    options?: RequestInit
): Promise<PersonFirstSeenListApi> => {
    return apiMutator<PersonFirstSeenListApi>(getAiObservabilityPeopleFirstSeenCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(peopleFirstSeenRequestApi),
    })
}

export const getAiObservabilityPeopleNewCountRetrieveUrl = (
    projectId: string,
    params?: AiObservabilityPeopleNewCountRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/people/new_count/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/people/new_count/`
}

/**
 * How many of the people the list shows for these parameters are new to the project's AI. Read apart from
 * the list, alongside its page, because it reads the days before the range.
 */
export const aiObservabilityPeopleNewCountRetrieve = async (
    projectId: string,
    params?: AiObservabilityPeopleNewCountRetrieveParams,
    options?: RequestInit
): Promise<PeopleNewCountApi> => {
    return apiMutator<PeopleNewCountApi>(getAiObservabilityPeopleNewCountRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilitySessionsListUrl = (projectId: string, params?: AiObservabilitySessionsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/sessions/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/sessions/`
}

/**
 * The project's sessions that have a trace in a date range, newest activity first, a page at a time. Each
 * session's facts cover all of it that the AI events retention holds, not only the traces in the range. Titles
 * and people are the sessions' previews and people.
 */
export const aiObservabilitySessionsList = async (
    projectId: string,
    params?: AiObservabilitySessionsListParams,
    options?: RequestInit
): Promise<SessionListApi> => {
    return apiMutator<SessionListApi>(getAiObservabilitySessionsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilitySessionsTurnsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilitySessionsTurnsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/sessions/${id}/turns/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/sessions/${id}/turns/`
}

/**
 * The session's traces a page at a time, one per turn, oldest first and in either direction. The session is
 * read over the AI events retention, or with an older timestamp hint, from just before the hint.
 */
export const aiObservabilitySessionsTurnsRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilitySessionsTurnsRetrieveParams,
    options?: RequestInit
): Promise<SessionTurnPageApi> => {
    return apiMutator<SessionTurnPageApi>(getAiObservabilitySessionsTurnsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilitySessionsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilitySessionsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/sessions/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/sessions/${id}/`
}

/**
 * One session with its facts, read over the window its turns are read in, for a direct link with no list row
 * to read it from.
 */
export const aiObservabilitySessionsRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilitySessionsRetrieveParams,
    options?: RequestInit
): Promise<SessionListItemApi> => {
    return apiMutator<SessionListItemApi>(getAiObservabilitySessionsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilitySessionsPeopleCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/sessions/people/`
}

/**
 * The person each session on a page ran for, which is its first trace's person, labeled by the project's
 * display name properties. A read, sent as a POST because a page of session ids may not fit in a query string.
 */
export const aiObservabilitySessionsPeopleCreate = async (
    projectId: string,
    sessionPageRequestApi: SessionPageRequestApi,
    options?: RequestInit
): Promise<SessionPeopleListApi> => {
    return apiMutator<SessionPeopleListApi>(getAiObservabilitySessionsPeopleCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionPageRequestApi),
    })
}

export const getAiObservabilitySessionsPreviewsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/sessions/previews/`
}

/**
 * The titles of a page of sessions: the user's message each session's first trace answered. A read, sent as a
 * POST because a page of session ids may not fit in a query string.
 */
export const aiObservabilitySessionsPreviewsCreate = async (
    projectId: string,
    sessionPageRequestApi: SessionPageRequestApi,
    options?: RequestInit
): Promise<SessionPreviewListApi> => {
    return apiMutator<SessionPreviewListApi>(getAiObservabilitySessionsPreviewsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(sessionPageRequestApi),
    })
}

export const getAiObservabilityToolsListUrl = (projectId: string, params?: AiObservabilityToolsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/tools/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/tools/`
}

/**
 * The tools that the project's generations call in a date range, a page at a time. Each tool says how its
 * calls moved from the period of the same length before the range, and how often its captured results
 * failed.
 */
export const aiObservabilityToolsList = async (
    projectId: string,
    params?: AiObservabilityToolsListParams,
    options?: RequestInit
): Promise<ToolListApi> => {
    return apiMutator<ToolListApi>(getAiObservabilityToolsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityToolsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityToolsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/tools/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/tools/${id}/`
}

/**
 * One tool over a date range, as the tools list shows it, with its calls in the period before the range.
 * Send the filters of the list it came from, so the two agree.
 */
export const aiObservabilityToolsRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityToolsRetrieveParams,
    options?: RequestInit
): Promise<ToolGroupDetailApi> => {
    return apiMutator<ToolGroupDetailApi>(getAiObservabilityToolsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityToolsTraceCallsCreateUrl = (
    projectId: string,
    params?: AiObservabilityToolsTraceCallsCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/tools/trace_calls/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/tools/trace_calls/`
}

/**
 * A read that writes nothing: how many times each trace called the tool in the date range and failed, with
 * the latest of each. It takes the trace ids in the body because a page of them does not fit in a query string.
 * Send the filters of the list the tool came from.
 */
export const aiObservabilityToolsTraceCallsCreate = async (
    projectId: string,
    toolTraceCallsRequestApi: ToolTraceCallsRequestApi,
    params?: AiObservabilityToolsTraceCallsCreateParams,
    options?: RequestInit
): Promise<ToolTraceCallListApi> => {
    return apiMutator<ToolTraceCallListApi>(getAiObservabilityToolsTraceCallsCreateUrl(projectId, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(toolTraceCallsRequestApi),
    })
}

export const getAiObservabilityToolsTraceSharesCreateUrl = (
    projectId: string,
    params?: AiObservabilityToolsTraceSharesCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/tools/trace_shares/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/tools/trace_shares/`
}

/**
 * A read that writes nothing: the share of the date range's traces that called each tool. It takes the keys
 * in the body because a page of them does not fit in a query string. Send the filters of the list the keys came
 * from.
 */
export const aiObservabilityToolsTraceSharesCreate = async (
    projectId: string,
    toolTraceSharesRequestApi: ToolTraceSharesRequestApi,
    params?: AiObservabilityToolsTraceSharesCreateParams,
    options?: RequestInit
): Promise<ToolTraceShareListApi> => {
    return apiMutator<ToolTraceShareListApi>(getAiObservabilityToolsTraceSharesCreateUrl(projectId, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(toolTraceSharesRequestApi),
    })
}

export const getAiObservabilityTracesListUrl = (projectId: string, params?: AiObservabilityTracesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/`
}

/**
 * The project's traces in a date range, newest first, a page at a time. The first page also carries how many
 * traces the selection holds.
 */
export const aiObservabilityTracesList = async (
    projectId: string,
    params?: AiObservabilityTracesListParams,
    options?: RequestInit
): Promise<TraceListApi> => {
    return apiMutator<TraceListApi>(getAiObservabilityTracesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesClustersRetrieveUrl = (
    projectId: string,
    id: string,
    params: AiObservabilityTracesClustersRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/clusters/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/clusters/`
}

/**
 * The clusters that list this trace, from the newest scheduled run of each clustering job that lists it.
 */
export const aiObservabilityTracesClustersRetrieve = async (
    projectId: string,
    id: string,
    params: AiObservabilityTracesClustersRetrieveParams,
    options?: RequestInit
): Promise<TraceClustersApi> => {
    return apiMutator<TraceClustersApi>(getAiObservabilityTracesClustersRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesDistributedTracesRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesDistributedTracesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/distributed_traces/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/distributed_traces/`
}

/**
 * The distributed traces in Tracing that the AI trace and its steps link to.
 */
export const aiObservabilityTracesDistributedTracesRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesDistributedTracesRetrieveParams,
    options?: RequestInit
): Promise<TraceDistributedTracesApi> => {
    return apiMutator<TraceDistributedTracesApi>(
        getAiObservabilityTracesDistributedTracesRetrieveUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityTracesEvaluationsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/${id}/evaluations/`
}

/**
 * A trace's evaluation results, newest first and at most 250, each with its outcome and label ready to render,
 * plus a roll-up of the latest run of each evaluation on each node.
 */
export const aiObservabilityTracesEvaluationsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TraceEvaluationResultsApi> => {
    return apiMutator<TraceEvaluationResultsApi>(getAiObservabilityTracesEvaluationsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesExportsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/${id}/exports/`
}

/**
 * Starts writing the trace and every node, inputs and outputs included, to a JSON file. Poll the export until it completes, then download it.
 */
export const aiObservabilityTracesExportsCreate = async (
    projectId: string,
    id: string,
    traceExportCreateApi?: TraceExportCreateApi,
    options?: RequestInit
): Promise<TraceExportApi> => {
    return apiMutator<TraceExportApi>(getAiObservabilityTracesExportsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(traceExportCreateApi),
    })
}

export const getAiObservabilityTracesExportsRetrieveUrl = (projectId: string, id: string, exportId: number) => {
    return `/api/projects/${projectId}/ai_observability/traces/${id}/exports/${exportId}/`
}

/**
 * The state of one of your exports of this trace.
 */
export const aiObservabilityTracesExportsRetrieve = async (
    projectId: string,
    id: string,
    exportId: number,
    options?: RequestInit
): Promise<TraceExportApi> => {
    return apiMutator<TraceExportApi>(getAiObservabilityTracesExportsRetrieveUrl(projectId, id, exportId), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesExportsContentRetrieveUrl = (
    projectId: string,
    id: string,
    exportId: number,
    params?: AiObservabilityTracesExportsContentRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/exports/${exportId}/content/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/exports/${exportId}/content/`
}

/**
 * Downloads a completed export as a JSON file.
 */
export const aiObservabilityTracesExportsContentRetrieve = async (
    projectId: string,
    id: string,
    exportId: number,
    params?: AiObservabilityTracesExportsContentRetrieveParams,
    options?: RequestInit
): Promise<TraceExportFileApi> => {
    return apiMutator<TraceExportFileApi>(
        getAiObservabilityTracesExportsContentRetrieveUrl(projectId, id, exportId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityTracesFeedbackRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesFeedbackRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/feedback/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/feedback/`
}

/**
 * End-user feedback on a trace: scores and comments from its feedback events, survey responses linked to it, and surveys shown but not answered.
 */
export const aiObservabilityTracesFeedbackRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesFeedbackRetrieveParams,
    options?: RequestInit
): Promise<TraceFeedbackApi> => {
    return apiMutator<TraceFeedbackApi>(getAiObservabilityTracesFeedbackRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesNodesRetrieveUrl = (
    projectId: string,
    id: string,
    nodeId: string,
    params?: AiObservabilityTracesNodesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/`
}

/**
 * One node of a trace: its input and output ready to render, its event name, uuid and timestamp, its error and its metadata. The raw event properties are on the `raw` read.
 */
export const aiObservabilityTracesNodesRetrieve = async (
    projectId: string,
    id: string,
    nodeId: string,
    params?: AiObservabilityTracesNodesRetrieveParams,
    options?: RequestInit
): Promise<TraceNodeDetailApi> => {
    return apiMutator<TraceNodeDetailApi>(getAiObservabilityTracesNodesRetrieveUrl(projectId, id, nodeId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesNodesDatasetItemRetrieveUrl = (
    projectId: string,
    id: string,
    nodeId: string,
    params: AiObservabilityTracesNodesDatasetItemRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/dataset_item/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/dataset_item/`
}

/**
 * One node of a trace as a dataset item: its input and output as ingested, and its custom properties as metadata. The root node gives the trace's input and output state with no metadata.
 */
export const aiObservabilityTracesNodesDatasetItemRetrieve = async (
    projectId: string,
    id: string,
    nodeId: string,
    params: AiObservabilityTracesNodesDatasetItemRetrieveParams,
    options?: RequestInit
): Promise<TraceNodeDatasetItemApi> => {
    return apiMutator<TraceNodeDatasetItemApi>(
        getAiObservabilityTracesNodesDatasetItemRetrieveUrl(projectId, id, nodeId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityTracesNodesParserTestCreateUrl = (
    projectId: string,
    id: string,
    nodeId: string,
    params?: AiObservabilityTracesNodesParserTestCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/parser_test/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/parser_test/`
}

/**
 * Tests a custom parser recipe against one node without saving it: the node's input and output as they would render with the parser saved, and whether it parses every side that the project's saved parsers leave unparsed.
 */
export const aiObservabilityTracesNodesParserTestCreate = async (
    projectId: string,
    id: string,
    nodeId: string,
    traceNodeParserTestRequestApi: TraceNodeParserTestRequestApi,
    params?: AiObservabilityTracesNodesParserTestCreateParams,
    options?: RequestInit
): Promise<TraceNodeParserTestApi> => {
    return apiMutator<TraceNodeParserTestApi>(
        getAiObservabilityTracesNodesParserTestCreateUrl(projectId, id, nodeId, params),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(traceNodeParserTestRequestApi),
        }
    )
}

export const getAiObservabilityTracesNodesRawRetrieveUrl = (
    projectId: string,
    id: string,
    nodeId: string,
    params?: AiObservabilityTracesNodesRawRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/raw/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/nodes/${nodeId}/raw/`
}

/**
 * One node of a trace as ingested: its event properties and the keys that hold its input, output and tools, with nothing normalized.
 */
export const aiObservabilityTracesNodesRawRetrieve = async (
    projectId: string,
    id: string,
    nodeId: string,
    params?: AiObservabilityTracesNodesRawRetrieveParams,
    options?: RequestInit
): Promise<TraceNodeRawApi> => {
    return apiMutator<TraceNodeRawApi>(getAiObservabilityTracesNodesRawRetrieveUrl(projectId, id, nodeId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesPullRequestRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesPullRequestRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/pull_request/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/pull_request/`
}

/**
 * The pull request the trace's git branch belongs to, from engineering analytics.
 */
export const aiObservabilityTracesPullRequestRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesPullRequestRetrieveParams,
    options?: RequestInit
): Promise<TracePullRequestLookupApi> => {
    return apiMutator<TracePullRequestLookupApi>(
        getAiObservabilityTracesPullRequestRetrieveUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getAiObservabilityTracesReviewRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/${id}/review/`
}

/**
 * The trace's human review with its scores ready to render, and the review queue the trace waits in.
 */
export const aiObservabilityTracesReviewRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TraceReviewStatusApi> => {
    return apiMutator<TraceReviewStatusApi>(getAiObservabilityTracesReviewRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesSearchRetrieveUrl = (
    projectId: string,
    id: string,
    params: AiObservabilityTracesSearchRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/search/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/search/`
}

/**
 * Find text in a trace's steps: each matching step in tree order with its number of occurrences.
 */
export const aiObservabilityTracesSearchRetrieve = async (
    projectId: string,
    id: string,
    params: AiObservabilityTracesSearchRetrieveParams,
    options?: RequestInit
): Promise<TraceSearchResultsApi> => {
    return apiMutator<TraceSearchResultsApi>(getAiObservabilityTracesSearchRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesSummaryRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/${id}/summary/`
}

/**
 * The trace's AI summary: pending while it is written, then ready with links to its steps, or failed with the reason. A summary is kept for an hour and shown only to users whose property access matches the requester's.
 */
export const aiObservabilityTracesSummaryRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TraceSummaryApi> => {
    return apiMutator<TraceSummaryApi>(getAiObservabilityTracesSummaryRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesSummaryCreateUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesSummaryCreateParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/summary/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/summary/`
}

/**
 * Request an AI summary of the trace. A ready summary is returned as is unless `regenerate` is set; otherwise a job starts writing one, or the request joins the job already writing it.
 */
export const aiObservabilityTracesSummaryCreate = async (
    projectId: string,
    id: string,
    traceSummaryRequestApi?: TraceSummaryRequestApi,
    params?: AiObservabilityTracesSummaryCreateParams,
    options?: RequestInit
): Promise<TraceSummaryApi> => {
    return apiMutator<TraceSummaryApi>(getAiObservabilityTracesSummaryCreateUrl(projectId, id, params), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(traceSummaryRequestApi),
    })
}

export const getAiObservabilityTracesRetrieveUrl = (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/${id}/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/${id}/`
}

/**
 * A trace ready to render: its tree with roll-ups, timeline, totals and person, without inputs or outputs.
 */
export const aiObservabilityTracesRetrieve = async (
    projectId: string,
    id: string,
    params?: AiObservabilityTracesRetrieveParams,
    options?: RequestInit
): Promise<TraceApi> => {
    return apiMutator<TraceApi>(getAiObservabilityTracesRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesAvailabilityCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/availability/`
}

export const aiObservabilityTracesAvailabilityCreate = async (
    projectId: string,
    traceAvailabilityRequestApi: TraceAvailabilityRequestApi,
    options?: RequestInit
): Promise<TraceAvailabilityApi> => {
    return apiMutator<TraceAvailabilityApi>(getAiObservabilityTracesAvailabilityCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(traceAvailabilityRequestApi),
    })
}

export const getAiObservabilityTracesMetricsListUrl = (
    projectId: string,
    params?: AiObservabilityTracesMetricsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/ai_observability/traces/metrics/?${stringifiedParams}`
        : `/api/projects/${projectId}/ai_observability/traces/metrics/`
}

/**
 * Six metrics for the project's traces in a date range, each compared with the period right before it, and
 * the same metrics for each hour or day of the range.
 */
export const aiObservabilityTracesMetricsList = async (
    projectId: string,
    params?: AiObservabilityTracesMetricsListParams,
    options?: RequestInit
): Promise<TraceMetricsApi> => {
    return apiMutator<TraceMetricsApi>(getAiObservabilityTracesMetricsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAiObservabilityTracesPeopleCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/people/`
}

/**
 * The person each trace on a page ran for, labeled by the project's display name properties.
 */
export const aiObservabilityTracesPeopleCreate = async (
    projectId: string,
    tracePageWithBoundsRequestApi: TracePageWithBoundsRequestApi,
    options?: RequestInit
): Promise<TracePeopleListApi> => {
    return apiMutator<TracePeopleListApi>(getAiObservabilityTracesPeopleCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(tracePageWithBoundsRequestApi),
    })
}

export const getAiObservabilityTracesPreviewsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/previews/`
}

/**
 * The input and output previews of a page of traces: the user's message each trace answered and its answer.
 */
export const aiObservabilityTracesPreviewsCreate = async (
    projectId: string,
    tracePageRequestApi: TracePageRequestApi,
    options?: RequestInit
): Promise<TracePreviewListApi> => {
    return apiMutator<TracePreviewListApi>(getAiObservabilityTracesPreviewsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(tracePageRequestApi),
    })
}

export const getAiObservabilityTracesSentimentCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/sentiment/`
}

/**
 * The sentiment of each trace on a page, from its sentiment evaluation results.
 */
export const aiObservabilityTracesSentimentCreate = async (
    projectId: string,
    tracePageWithBoundsRequestApi: TracePageWithBoundsRequestApi,
    options?: RequestInit
): Promise<TraceSentimentListApi> => {
    return apiMutator<TraceSentimentListApi>(getAiObservabilityTracesSentimentCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(tracePageWithBoundsRequestApi),
    })
}

export const getAiObservabilityTracesTurnsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/ai_observability/traces/turns/`
}

/**
 * The turns of a page of traces: what each trace added to its conversation, with the answer it gave.
 */
export const aiObservabilityTracesTurnsCreate = async (
    projectId: string,
    traceTurnsRequestApi: TraceTurnsRequestApi,
    options?: RequestInit
): Promise<TraceTurnListApi> => {
    return apiMutator<TraceTurnListApi>(getAiObservabilityTracesTurnsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(traceTurnsRequestApi),
    })
}

export const getDatasetItemsListUrl = (projectId: string, params: DatasetItemsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/dataset_items/?${stringifiedParams}`
        : `/api/projects/${projectId}/dataset_items/`
}

/**
 * List a dataset's current items or its exact contents at a prior revision.
 */
export const datasetItemsList = async (
    projectId: string,
    params: DatasetItemsListParams,
    options?: RequestInit
): Promise<PaginatedDatasetItemReadListApi> => {
    return apiMutator<PaginatedDatasetItemReadListApi>(getDatasetItemsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetItemsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/dataset_items/`
}

/**
 * Create an item and its first immutable version. An identical client item ID retry returns the existing item. A different payload or an archived match returns a conflict.
 */
export const datasetItemsCreate = async (
    projectId: string,
    datasetItemCreateApi: DatasetItemCreateApi,
    options?: RequestInit
): Promise<DatasetItemReadApi> => {
    return apiMutator<DatasetItemReadApi>(getDatasetItemsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetItemCreateApi),
    })
}

export const getDatasetItemsRetrieveUrl = (
    projectId: string,
    datasetItemId: string,
    params?: DatasetItemsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/dataset_items/${datasetItemId}/?${stringifiedParams}`
        : `/api/projects/${projectId}/dataset_items/${datasetItemId}/`
}

/**
 * Retrieve the current item version or the version visible at an exact dataset revision.
 */
export const datasetItemsRetrieve = async (
    projectId: string,
    datasetItemId: string,
    params?: DatasetItemsRetrieveParams,
    options?: RequestInit
): Promise<DatasetItemReadApi> => {
    return apiMutator<DatasetItemReadApi>(getDatasetItemsRetrieveUrl(projectId, datasetItemId, params), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetItemsPartialUpdateUrl = (projectId: string, datasetItemId: string) => {
    return `/api/projects/${projectId}/dataset_items/${datasetItemId}/`
}

/**
 * Create a new immutable item version from editable fields.
 */
export const datasetItemsPartialUpdate = async (
    projectId: string,
    datasetItemId: string,
    datasetItemsPartialUpdateBody?: DatasetItemsPartialUpdateBody,
    options?: RequestInit
): Promise<DatasetItemReadApi> => {
    return apiMutator<DatasetItemReadApi>(getDatasetItemsPartialUpdateUrl(projectId, datasetItemId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetItemsPartialUpdateBody),
    })
}

export const getDatasetItemsArchiveUrl = (projectId: string, datasetItemId: string) => {
    return `/api/projects/${projectId}/dataset_items/${datasetItemId}/archive/`
}

/**
 * Archive an active item by creating a new immutable version.
 */
export const datasetItemsArchive = async (
    projectId: string,
    datasetItemId: string,
    datasetItemArchiveApi: DatasetItemArchiveApi,
    options?: RequestInit
): Promise<DatasetItemReadApi> => {
    return apiMutator<DatasetItemReadApi>(getDatasetItemsArchiveUrl(projectId, datasetItemId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetItemArchiveApi),
    })
}

export const getDatasetItemsRestoreUrl = (projectId: string, datasetItemId: string) => {
    return `/api/projects/${projectId}/dataset_items/${datasetItemId}/restore/`
}

/**
 * Restore an archived item by copying content into a new immutable version.
 */
export const datasetItemsRestore = async (
    projectId: string,
    datasetItemId: string,
    datasetItemRestoreApi: DatasetItemRestoreApi,
    options?: RequestInit
): Promise<DatasetItemReadApi> => {
    return apiMutator<DatasetItemReadApi>(getDatasetItemsRestoreUrl(projectId, datasetItemId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetItemRestoreApi),
    })
}

export const getDatasetItemsVersionsListUrl = (
    projectId: string,
    datasetItemId: string,
    params?: DatasetItemsVersionsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/dataset_items/${datasetItemId}/versions/?${stringifiedParams}`
        : `/api/projects/${projectId}/dataset_items/${datasetItemId}/versions/`
}

/**
 * List every immutable version of an item, newest first.
 */
export const datasetItemsVersionsList = async (
    projectId: string,
    datasetItemId: string,
    params?: DatasetItemsVersionsListParams,
    options?: RequestInit
): Promise<PaginatedDatasetItemReadListApi> => {
    return apiMutator<PaginatedDatasetItemReadListApi>(
        getDatasetItemsVersionsListUrl(projectId, datasetItemId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getDatasetsListUrl = (projectId: string, params?: DatasetsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/datasets/?${stringifiedParams}`
        : `/api/projects/${projectId}/datasets/`
}

/**
 * List active datasets by default, or archived datasets when requested.
 */
export const datasetsList = async (
    projectId: string,
    params?: DatasetsListParams,
    options?: RequestInit
): Promise<PaginatedDatasetReadListApi> => {
    return apiMutator<PaginatedDatasetReadListApi>(getDatasetsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/datasets/`
}

/**
 * Create an empty dataset. Its first revision is created with its first item.
 */
export const datasetsCreate = async (
    projectId: string,
    datasetCreateApi: DatasetCreateApi,
    options?: RequestInit
): Promise<DatasetReadApi> => {
    return apiMutator<DatasetReadApi>(getDatasetsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetCreateApi),
    })
}

export const getDatasetsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/`
}

/**
 * Retrieve an active or archived dataset.
 */
export const datasetsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<DatasetReadApi> => {
    return apiMutator<DatasetReadApi>(getDatasetsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/`
}

/**
 * Update descriptive dataset fields without changing its revision.
 */
export const datasetsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedDatasetUpdateApi?: PatchedDatasetUpdateApi,
    options?: RequestInit
): Promise<DatasetReadApi> => {
    return apiMutator<DatasetReadApi>(getDatasetsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedDatasetUpdateApi),
    })
}

export const getDatasetsArchiveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/archive/`
}

/**
 * Archive a dataset. Archived datasets remain readable and reject item mutations.
 */
export const datasetsArchive = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<DatasetReadApi> => {
    return apiMutator<DatasetReadApi>(getDatasetsArchiveUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getDatasetsExportsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/exports/`
}

/**
 * Create an asynchronous JSONL export pinned to an immutable dataset revision.
 */
export const datasetsExportsCreate = async (
    projectId: string,
    id: string,
    datasetExportCreateApi?: DatasetExportCreateApi,
    options?: RequestInit
): Promise<DatasetExportReadApi> => {
    return apiMutator<DatasetExportReadApi>(getDatasetsExportsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetExportCreateApi),
    })
}

export const getDatasetsExportsRetrieveUrl = (projectId: string, id: string, exportId: string) => {
    return `/api/projects/${projectId}/datasets/${id}/exports/${exportId}/`
}

/**
 * Check the status of a dataset export created by the current user.
 */
export const datasetsExportsRetrieve = async (
    projectId: string,
    id: string,
    exportId: string,
    options?: RequestInit
): Promise<DatasetExportReadApi> => {
    return apiMutator<DatasetExportReadApi>(getDatasetsExportsRetrieveUrl(projectId, id, exportId), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetsExportsContentRetrieveUrl = (projectId: string, id: string, exportId: string) => {
    return `/api/projects/${projectId}/datasets/${id}/exports/${exportId}/content/`
}

/**
 * Download a completed dataset JSONL export.
 */
export const datasetsExportsContentRetrieve = async (
    projectId: string,
    id: string,
    exportId: string,
    options?: RequestInit
): Promise<Response> => {
    return apiMutator<Response>(getDatasetsExportsContentRetrieveUrl(projectId, id, exportId), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetsExtendRetentionCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/extend_retention/`
}

/**
 * Refresh retention for a dataset and optionally one revision. Project secret API keys require dataset:write. Users need read access to the dataset.
 */
export const datasetsExtendRetentionCreate = async (
    projectId: string,
    id: string,
    datasetExtendRetentionApi?: DatasetExtendRetentionApi,
    options?: RequestInit
): Promise<DatasetRetentionEntryApi> => {
    return apiMutator<DatasetRetentionEntryApi>(getDatasetsExtendRetentionCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(datasetExtendRetentionApi),
    })
}

export const getDatasetsRestoreUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/datasets/${id}/restore/`
}

/**
 * Restore an archived dataset without changing its item states.
 */
export const datasetsRestore = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<DatasetReadApi> => {
    return apiMutator<DatasetReadApi>(getDatasetsRestoreUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getDatasetsRevisionsListUrl = (projectId: string, id: string, params?: DatasetsRevisionsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/datasets/${id}/revisions/?${stringifiedParams}`
        : `/api/projects/${projectId}/datasets/${id}/revisions/`
}

/**
 * List immutable dataset revisions, newest first.
 */
export const datasetsRevisionsList = async (
    projectId: string,
    id: string,
    params?: DatasetsRevisionsListParams,
    options?: RequestInit
): Promise<PaginatedDatasetRevisionReadListApi> => {
    return apiMutator<PaginatedDatasetRevisionReadListApi>(getDatasetsRevisionsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getDatasetsRetentionRetrieveUrl = (projectId: string, params?: DatasetsRetentionRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/datasets/retention/?${stringifiedParams}`
        : `/api/projects/${projectId}/datasets/retention/`
}

/**
 * Find accessible datasets and older revisions within seven days of expiry without refreshing their retention.
 */
export const datasetsRetentionRetrieve = async (
    projectId: string,
    params?: DatasetsRetentionRetrieveParams,
    options?: RequestInit
): Promise<DatasetRetentionReadApi> => {
    return apiMutator<DatasetRetentionReadApi>(getDatasetsRetentionRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationDirectoriesListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_directories/`
}

export const evaluationDirectoriesList = async (
    projectId: string,
    options?: RequestInit
): Promise<EvaluationDirectoryApi[]> => {
    return apiMutator<EvaluationDirectoryApi[]>(getEvaluationDirectoriesListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationDirectoriesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_directories/`
}

export const evaluationDirectoriesCreate = async (
    projectId: string,
    evaluationDirectoryApi: NonReadonly<EvaluationDirectoryApi>,
    options?: RequestInit
): Promise<EvaluationDirectoryApi> => {
    return apiMutator<EvaluationDirectoryApi>(getEvaluationDirectoriesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationDirectoryApi),
    })
}

export const getEvaluationDirectoriesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_directories/${id}/`
}

export const evaluationDirectoriesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationDirectoryApi> => {
    return apiMutator<EvaluationDirectoryApi>(getEvaluationDirectoriesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationDirectoriesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_directories/${id}/`
}

export const evaluationDirectoriesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedEvaluationDirectoryApi?: NonReadonly<PatchedEvaluationDirectoryApi>,
    options?: RequestInit
): Promise<EvaluationDirectoryApi> => {
    return apiMutator<EvaluationDirectoryApi>(getEvaluationDirectoriesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedEvaluationDirectoryApi),
    })
}

export const getEvaluationDirectoriesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_directories/${id}/`
}

export const evaluationDirectoriesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getEvaluationDirectoriesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getEvaluationRunsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_runs/`
}

/**
 * Create a new evaluation run.
 *
 * This endpoint validates the request and enqueues a Temporal workflow
 * to asynchronously execute the evaluation.
 */
export const evaluationRunsCreate = async (
    projectId: string,
    evaluationRunRequestApi: EvaluationRunRequestApi,
    options?: RequestInit
): Promise<EvaluationRunResponseApi> => {
    return apiMutator<EvaluationRunResponseApi>(getEvaluationRunsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationRunRequestApi),
    })
}

export const getEvaluationSuggestionsListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/`
}

/**
 * The latest suggestions. Loading them records the visit, and the first visit starts a run.
 */
export const evaluationSuggestionsList = async (
    projectId: string,
    options?: RequestInit
): Promise<EvalSuggestionListApi> => {
    return apiMutator<EvalSuggestionListApi>(getEvaluationSuggestionsListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationSuggestionsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/${id}/`
}

/**
 * One suggestion, whatever its status. The evaluation page reads it to show a proposed fix.
 */
export const evaluationSuggestionsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvalSuggestionApi> => {
    return apiMutator<EvalSuggestionApi>(getEvaluationSuggestionsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationSuggestionsAcceptCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/${id}/accept/`
}

/**
 * Create the evaluation from the suggestion, enabled, and run it on recent data. Safe to repeat.
 */
export const evaluationSuggestionsAcceptCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvalSuggestionAcceptApi> => {
    return apiMutator<EvalSuggestionAcceptApi>(getEvaluationSuggestionsAcceptCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getEvaluationSuggestionsAcceptEstimateRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/${id}/accept_estimate/`
}

/**
 * What accepting would run on recent data, and what a judge would cost, for the confirm step.
 */
export const evaluationSuggestionsAcceptEstimateRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvalSuggestionEstimateApi> => {
    return apiMutator<EvalSuggestionEstimateApi>(getEvaluationSuggestionsAcceptEstimateRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationSuggestionsApplyFixCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/${id}/apply_fix/`
}

/**
 * Apply a fix_eval suggestion's change to the evaluation it repairs.
 */
export const evaluationSuggestionsApplyFixCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvalSuggestionApi> => {
    return apiMutator<EvalSuggestionApi>(getEvaluationSuggestionsApplyFixCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getEvaluationSuggestionsDismissCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/${id}/dismiss/`
}

/**
 * Hide the suggestion. The same suggestion stays hidden for 90 days.
 */
export const evaluationSuggestionsDismissCreate = async (
    projectId: string,
    id: string,
    evalSuggestionDismissApi?: EvalSuggestionDismissApi,
    options?: RequestInit
): Promise<EvalSuggestionApi> => {
    return apiMutator<EvalSuggestionApi>(getEvaluationSuggestionsDismissCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evalSuggestionDismissApi),
    })
}

export const getEvaluationSuggestionsSettingsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/settings/`
}

/**
 * Whether the project gets suggestions.
 */
export const evaluationSuggestionsSettingsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<EvalSuggestionSettingsApi> => {
    return apiMutator<EvalSuggestionSettingsApi>(getEvaluationSuggestionsSettingsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationSuggestionsSettingsPartialUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluation_suggestions/settings/`
}

/**
 * Turn suggestions off or back on for the project. A body without `enabled` changes nothing.
 */
export const evaluationSuggestionsSettingsPartialUpdate = async (
    projectId: string,
    patchedEvalSuggestionSettingsApi?: PatchedEvalSuggestionSettingsApi,
    options?: RequestInit
): Promise<EvalSuggestionSettingsApi> => {
    return apiMutator<EvalSuggestionSettingsApi>(getEvaluationSuggestionsSettingsPartialUpdateUrl(projectId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedEvalSuggestionSettingsApi),
    })
}

export const getEvaluationsListUrl = (projectId: string, params?: EvaluationsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/evaluations/?${stringifiedParams}`
        : `/api/projects/${projectId}/evaluations/`
}

export const evaluationsList = async (
    projectId: string,
    params?: EvaluationsListParams,
    options?: RequestInit
): Promise<PaginatedEvaluationListApi> => {
    return apiMutator<PaginatedEvaluationListApi>(getEvaluationsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluations/`
}

export const evaluationsCreate = async (
    projectId: string,
    evaluationApi: NonReadonly<EvaluationApi>,
    options?: RequestInit
): Promise<EvaluationApi> => {
    return apiMutator<EvaluationApi>(getEvaluationsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationApi),
    })
}

export const getEvaluationsBackfillsListUrl = (
    projectId: string,
    evaluationId: string,
    params?: EvaluationsBackfillsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/?${stringifiedParams}`
        : `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/`
}

/**
 * Historical runs of one evaluation over a closed time window (nested under an evaluation).
 */
export const evaluationsBackfillsList = async (
    projectId: string,
    evaluationId: string,
    params?: EvaluationsBackfillsListParams,
    options?: RequestInit
): Promise<PaginatedEvaluationBackfillListApi> => {
    return apiMutator<PaginatedEvaluationBackfillListApi>(
        getEvaluationsBackfillsListUrl(projectId, evaluationId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getEvaluationsBackfillsCreateUrl = (projectId: string, evaluationId: string) => {
    return `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/`
}

/**
 * Create a backfill: freeze the conditions, count the units, start the walk.
 */
export const evaluationsBackfillsCreate = async (
    projectId: string,
    evaluationId: string,
    evaluationBackfillRequestApi: EvaluationBackfillRequestApi,
    options?: RequestInit
): Promise<EvaluationBackfillApi> => {
    return apiMutator<EvaluationBackfillApi>(getEvaluationsBackfillsCreateUrl(projectId, evaluationId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationBackfillRequestApi),
    })
}

export const getEvaluationsBackfillsRetrieveUrl = (projectId: string, evaluationId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/${id}/`
}

/**
 * Historical runs of one evaluation over a closed time window (nested under an evaluation).
 */
export const evaluationsBackfillsRetrieve = async (
    projectId: string,
    evaluationId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationBackfillApi> => {
    return apiMutator<EvaluationBackfillApi>(getEvaluationsBackfillsRetrieveUrl(projectId, evaluationId, id), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsBackfillsCancelCreateUrl = (projectId: string, evaluationId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/${id}/cancel/`
}

/**
 * Stop a running backfill. Evaluations already dispatched still finish.
 */
export const evaluationsBackfillsCancelCreate = async (
    projectId: string,
    evaluationId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationBackfillApi> => {
    return apiMutator<EvaluationBackfillApi>(getEvaluationsBackfillsCancelCreateUrl(projectId, evaluationId, id), {
        ...options,
        method: 'POST',
    })
}

export const getEvaluationsBackfillsEstimateCreateUrl = (projectId: string, evaluationId: string) => {
    return `/api/projects/${projectId}/evaluations/${evaluationId}/backfills/estimate/`
}

/**
 * Count what a backfill over the given window would evaluate, without creating one.
 */
export const evaluationsBackfillsEstimateCreate = async (
    projectId: string,
    evaluationId: string,
    evaluationBackfillRequestApi: EvaluationBackfillRequestApi,
    options?: RequestInit
): Promise<EvaluationBackfillEstimateApi> => {
    return apiMutator<EvaluationBackfillEstimateApi>(
        getEvaluationsBackfillsEstimateCreateUrl(projectId, evaluationId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(evaluationBackfillRequestApi),
        }
    )
}

export const getEvaluationsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${id}/`
}

export const evaluationsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationApi> => {
    return apiMutator<EvaluationApi>(getEvaluationsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${id}/`
}

export const evaluationsUpdate = async (
    projectId: string,
    id: string,
    evaluationApi: NonReadonly<EvaluationApi>,
    options?: RequestInit
): Promise<EvaluationApi> => {
    return apiMutator<EvaluationApi>(getEvaluationsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationApi),
    })
}

export const getEvaluationsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${id}/`
}

export const evaluationsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedEvaluationApi?: NonReadonly<PatchedEvaluationApi>,
    options?: RequestInit
): Promise<EvaluationApi> => {
    return apiMutator<EvaluationApi>(getEvaluationsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedEvaluationApi),
    })
}

export const getEvaluationsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/evaluations/${id}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const evaluationsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<unknown> => {
    return apiMutator<unknown>(getEvaluationsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getEvaluationsRunsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: EvaluationsRunsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/evaluations/${id}/runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/evaluations/${id}/runs/`
}

/**
 * One evaluation's latest runs in a period, newest first, optionally only the passed, failed or N/A ones.
 */
export const evaluationsRunsRetrieve = async (
    projectId: string,
    id: string,
    params?: EvaluationsRunsRetrieveParams,
    options?: RequestInit
): Promise<EvaluationRunsApi> => {
    return apiMutator<EvaluationRunsApi>(getEvaluationsRunsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsScoreDistributionRetrieveUrl = (
    projectId: string,
    id: string,
    params?: EvaluationsScoreDistributionRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/evaluations/${id}/score_distribution/?${stringifiedParams}`
        : `/api/projects/${projectId}/evaluations/${id}/score_distribution/`
}

/**
 * How one numeric evaluation's scores in a period spread across its configured scale.
 */
export const evaluationsScoreDistributionRetrieve = async (
    projectId: string,
    id: string,
    params?: EvaluationsScoreDistributionRetrieveParams,
    options?: RequestInit
): Promise<ScoreHistogramApi> => {
    return apiMutator<ScoreHistogramApi>(getEvaluationsScoreDistributionRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsOverviewRetrieveUrl = (projectId: string, params?: EvaluationsOverviewRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/evaluations/overview/?${stringifiedParams}`
        : `/api/projects/${projectId}/evaluations/overview/`
}

/**
 * Each evaluation's results over a period, compared with the period of equal length before it.
 */
export const evaluationsOverviewRetrieve = async (
    projectId: string,
    params?: EvaluationsOverviewRetrieveParams,
    options?: RequestInit
): Promise<EvaluationsOverviewApi> => {
    return apiMutator<EvaluationsOverviewApi>(getEvaluationsOverviewRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEvaluationsSampleTrafficCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluations/sample_traffic/`
}

/**
 * The latest units an unsaved evaluation would run on, newest first.
 */
export const evaluationsSampleTrafficCreate = async (
    projectId: string,
    evaluationSampleTrafficRequestApi?: EvaluationSampleTrafficRequestApi,
    options?: RequestInit
): Promise<EvaluationSampleTrafficResponseApi> => {
    return apiMutator<EvaluationSampleTrafficResponseApi>(getEvaluationsSampleTrafficCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationSampleTrafficRequestApi),
    })
}

export const getEvaluationsTestHogCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluations/test_hog/`
}

/**
 * Test Hog evaluation code against sample events without saving.
 */
export const evaluationsTestHogCreate = async (
    projectId: string,
    testHogRequestApi: TestHogRequestApi,
    options?: RequestInit
): Promise<TestHogResponseApi> => {
    return apiMutator<TestHogResponseApi>(getEvaluationsTestHogCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(testHogRequestApi),
    })
}

export const getEvaluationsTestOnSampleCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/evaluations/test_on_sample/`
}

/**
 * Run an unsaved LLM judge on a few samples. Saves nothing and emits no results.
 */
export const evaluationsTestOnSampleCreate = async (
    projectId: string,
    evaluationTestOnSampleRequestApi: NonReadonly<EvaluationTestOnSampleRequestApi>,
    options?: RequestInit
): Promise<TestHogResponseApi> => {
    return apiMutator<TestHogResponseApi>(getEvaluationsTestOnSampleCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationTestOnSampleRequestApi),
    })
}

export const getLlmAnalyticsClusteringConfigListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_config/`
}

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const llmAnalyticsClusteringConfigList = async (
    projectId: string,
    options?: RequestInit
): Promise<ClusteringConfigApi> => {
    return apiMutator<ClusteringConfigApi>(getLlmAnalyticsClusteringConfigListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsClusteringConfigSetEnabledCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_config/set_enabled/`
}

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const llmAnalyticsClusteringConfigSetEnabledCreate = async (
    projectId: string,
    clusteringConfigSetEnabledApi: ClusteringConfigSetEnabledApi,
    options?: RequestInit
): Promise<ClusteringConfigApi> => {
    return apiMutator<ClusteringConfigApi>(getLlmAnalyticsClusteringConfigSetEnabledCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clusteringConfigSetEnabledApi),
    })
}

export const getLlmAnalyticsClusteringConfigSetEventFiltersCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_config/set_event_filters/`
}

/**
 * Team-level clustering configuration (event filters for automated pipelines).
 */
export const llmAnalyticsClusteringConfigSetEventFiltersCreate = async (
    projectId: string,
    clusteringConfigSetEventFiltersApi: ClusteringConfigSetEventFiltersApi,
    options?: RequestInit
): Promise<ClusteringConfigApi> => {
    return apiMutator<ClusteringConfigApi>(getLlmAnalyticsClusteringConfigSetEventFiltersCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clusteringConfigSetEventFiltersApi),
    })
}

export const getLlmAnalyticsClusteringJobsListUrl = (
    projectId: string,
    params?: LlmAnalyticsClusteringJobsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/clustering_jobs/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/clustering_jobs/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsList = async (
    projectId: string,
    params?: LlmAnalyticsClusteringJobsListParams,
    options?: RequestInit
): Promise<PaginatedClusteringJobListApi> => {
    return apiMutator<PaginatedClusteringJobListApi>(getLlmAnalyticsClusteringJobsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsClusteringJobsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_jobs/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsCreate = async (
    projectId: string,
    clusteringJobApi: NonReadonly<ClusteringJobApi>,
    options?: RequestInit
): Promise<ClusteringJobApi> => {
    return apiMutator<ClusteringJobApi>(getLlmAnalyticsClusteringJobsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clusteringJobApi),
    })
}

export const getLlmAnalyticsClusteringJobsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_jobs/${id}/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ClusteringJobApi> => {
    return apiMutator<ClusteringJobApi>(getLlmAnalyticsClusteringJobsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsClusteringJobsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_jobs/${id}/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsUpdate = async (
    projectId: string,
    id: string,
    clusteringJobApi: NonReadonly<ClusteringJobApi>,
    options?: RequestInit
): Promise<ClusteringJobApi> => {
    return apiMutator<ClusteringJobApi>(getLlmAnalyticsClusteringJobsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clusteringJobApi),
    })
}

export const getLlmAnalyticsClusteringJobsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_jobs/${id}/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedClusteringJobApi?: NonReadonly<PatchedClusteringJobApi>,
    options?: RequestInit
): Promise<ClusteringJobApi> => {
    return apiMutator<ClusteringJobApi>(getLlmAnalyticsClusteringJobsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedClusteringJobApi),
    })
}

export const getLlmAnalyticsClusteringJobsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_jobs/${id}/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsClusteringJobsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsClusteringJobsRunFocusRetrieveUrl = (
    projectId: string,
    params: LlmAnalyticsClusteringJobsRunFocusRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/clustering_jobs/run_focus/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/clustering_jobs/run_focus/`
}

/**
 * CRUD for clustering job configurations (max 10 per team).
 */
export const llmAnalyticsClusteringJobsRunFocusRetrieve = async (
    projectId: string,
    params: LlmAnalyticsClusteringJobsRunFocusRetrieveParams,
    options?: RequestInit
): Promise<PatternRunFocusApi> => {
    return apiMutator<PatternRunFocusApi>(getLlmAnalyticsClusteringJobsRunFocusRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsClusteringRunsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/clustering_runs/`
}

/**
 * Trigger a new clustering workflow run.
 *
 * This endpoint validates the request parameters and starts a Temporal workflow
 * to perform trace clustering with the specified configuration.
 */
export const llmAnalyticsClusteringRunsCreate = async (
    projectId: string,
    clusteringRunRequestApi?: ClusteringRunRequestApi,
    options?: RequestInit
): Promise<ClusteringRunRequestApi> => {
    return apiMutator<ClusteringRunRequestApi>(getLlmAnalyticsClusteringRunsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clusteringRunRequestApi),
    })
}

export const getLlmAnalyticsEvaluationConfigRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_config/`
}

/**
 * Get the evaluation config for this team
 */
export const llmAnalyticsEvaluationConfigRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<EvaluationConfigApi> => {
    return apiMutator<EvaluationConfigApi>(getLlmAnalyticsEvaluationConfigRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsEvaluationConfigSetActiveKeyCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_config/set_active_key/`
}

/**
 * Set the active provider key for evaluations
 */
export const llmAnalyticsEvaluationConfigSetActiveKeyCreate = async (
    projectId: string,
    evaluationConfigSetActiveKeyRequestApi: EvaluationConfigSetActiveKeyRequestApi,
    options?: RequestInit
): Promise<EvaluationConfigApi> => {
    return apiMutator<EvaluationConfigApi>(getLlmAnalyticsEvaluationConfigSetActiveKeyCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationConfigSetActiveKeyRequestApi),
    })
}

export const getLlmAnalyticsEvaluationReportsListUrl = (
    projectId: string,
    params?: LlmAnalyticsEvaluationReportsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/evaluation_reports/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/evaluation_reports/`
}

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const llmAnalyticsEvaluationReportsList = async (
    projectId: string,
    params?: LlmAnalyticsEvaluationReportsListParams,
    options?: RequestInit
): Promise<PaginatedEvaluationReportListApi> => {
    return apiMutator<PaginatedEvaluationReportListApi>(getLlmAnalyticsEvaluationReportsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsEvaluationReportsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/`
}

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const llmAnalyticsEvaluationReportsCreate = async (
    projectId: string,
    evaluationReportApi: NonReadonly<EvaluationReportApi>,
    options?: RequestInit
): Promise<EvaluationReportApi> => {
    return apiMutator<EvaluationReportApi>(getLlmAnalyticsEvaluationReportsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationReportApi),
    })
}

export const getLlmAnalyticsEvaluationReportsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/`
}

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const llmAnalyticsEvaluationReportsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationReportApi> => {
    return apiMutator<EvaluationReportApi>(getLlmAnalyticsEvaluationReportsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsEvaluationReportsUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/`
}

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const llmAnalyticsEvaluationReportsUpdate = async (
    projectId: string,
    id: string,
    evaluationReportUpdateApi?: NonReadonly<EvaluationReportUpdateApi>,
    options?: RequestInit
): Promise<EvaluationReportUpdateApi> => {
    return apiMutator<EvaluationReportUpdateApi>(getLlmAnalyticsEvaluationReportsUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(evaluationReportUpdateApi),
    })
}

export const getLlmAnalyticsEvaluationReportsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/`
}

/**
 * CRUD for evaluation report configurations + report run history.
 */
export const llmAnalyticsEvaluationReportsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedEvaluationReportUpdateApi?: NonReadonly<PatchedEvaluationReportUpdateApi>,
    options?: RequestInit
): Promise<EvaluationReportUpdateApi> => {
    return apiMutator<EvaluationReportUpdateApi>(getLlmAnalyticsEvaluationReportsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedEvaluationReportUpdateApi),
    })
}

export const getLlmAnalyticsEvaluationReportsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/`
}

/**
 * Evaluation report configs are deleted only when their evaluation is deleted. Use PATCH enabled=false to stop delivery.
 */
export const llmAnalyticsEvaluationReportsDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getLlmAnalyticsEvaluationReportsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsEvaluationReportsGenerateCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/generate/`
}

/**
 * Trigger immediate report generation.
 */
export const llmAnalyticsEvaluationReportsGenerateCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<EvaluationReportGenerateResponseApi> => {
    return apiMutator<EvaluationReportGenerateResponseApi>(
        getLlmAnalyticsEvaluationReportsGenerateCreateUrl(projectId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getLlmAnalyticsEvaluationReportsRunsListUrl = (
    projectId: string,
    id: string,
    params?: LlmAnalyticsEvaluationReportsRunsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/evaluation_reports/${id}/runs/`
}

/**
 * List report runs (history) for this report.
 */
export const llmAnalyticsEvaluationReportsRunsList = async (
    projectId: string,
    id: string,
    params?: LlmAnalyticsEvaluationReportsRunsListParams,
    options?: RequestInit
): Promise<PaginatedEvaluationReportRunListApi> => {
    return apiMutator<PaginatedEvaluationReportRunListApi>(
        getLlmAnalyticsEvaluationReportsRunsListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getLlmAnalyticsModelsRetrieveUrl = (projectId: string, params?: LlmAnalyticsModelsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/models/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/models/`
}

/**
 * List available models, for one provider or for every supported provider.
 */
export const llmAnalyticsModelsRetrieve = async (
    projectId: string,
    params?: LlmAnalyticsModelsRetrieveParams,
    options?: RequestInit
): Promise<LLMModelsListResponseApi> => {
    return apiMutator<LLMModelsListResponseApi>(getLlmAnalyticsModelsRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsParserRecipesListUrl = (
    projectId: string,
    params?: LlmAnalyticsParserRecipesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/parser_recipes/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/parser_recipes/`
}

export const llmAnalyticsParserRecipesList = async (
    projectId: string,
    params?: LlmAnalyticsParserRecipesListParams,
    options?: RequestInit
): Promise<PaginatedParserRecipeListApi> => {
    return apiMutator<PaginatedParserRecipeListApi>(getLlmAnalyticsParserRecipesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsParserRecipesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/parser_recipes/`
}

export const llmAnalyticsParserRecipesCreate = async (
    projectId: string,
    parserRecipeApi: NonReadonly<ParserRecipeApi>,
    options?: RequestInit
): Promise<ParserRecipeApi> => {
    return apiMutator<ParserRecipeApi>(getLlmAnalyticsParserRecipesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(parserRecipeApi),
    })
}

export const getLlmAnalyticsParserRecipesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/parser_recipes/${id}/`
}

export const llmAnalyticsParserRecipesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ParserRecipeApi> => {
    return apiMutator<ParserRecipeApi>(getLlmAnalyticsParserRecipesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsParserRecipesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/parser_recipes/${id}/`
}

export const llmAnalyticsParserRecipesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedParserRecipeApi?: NonReadonly<PatchedParserRecipeApi>,
    options?: RequestInit
): Promise<ParserRecipeApi> => {
    return apiMutator<ParserRecipeApi>(getLlmAnalyticsParserRecipesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedParserRecipeApi),
    })
}

export const getLlmAnalyticsParserRecipesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/parser_recipes/${id}/`
}

export const llmAnalyticsParserRecipesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsParserRecipesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsProviderKeyValidationsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_key_validations/`
}

/**
 * Validate LLM provider API keys without persisting them
 */
export const llmAnalyticsProviderKeyValidationsCreate = async (
    projectId: string,
    options?: RequestInit
): Promise<LlmAnalyticsProviderKeyValidationsCreate200> => {
    return apiMutator<LlmAnalyticsProviderKeyValidationsCreate200>(
        getLlmAnalyticsProviderKeyValidationsCreateUrl(projectId),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getLlmAnalyticsProviderKeysListUrl = (projectId: string, params?: LlmAnalyticsProviderKeysListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/provider_keys/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/provider_keys/`
}

export const llmAnalyticsProviderKeysList = async (
    projectId: string,
    params?: LlmAnalyticsProviderKeysListParams,
    options?: RequestInit
): Promise<PaginatedLLMProviderKeyListApi> => {
    return apiMutator<PaginatedLLMProviderKeyListApi>(getLlmAnalyticsProviderKeysListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsProviderKeysCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/`
}

export const llmAnalyticsProviderKeysCreate = async (
    projectId: string,
    lLMProviderKeyApi: NonReadonly<LLMProviderKeyApi>,
    options?: RequestInit
): Promise<LLMProviderKeyApi> => {
    return apiMutator<LLMProviderKeyApi>(getLlmAnalyticsProviderKeysCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMProviderKeyApi),
    })
}

export const getLlmAnalyticsProviderKeysRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/`
}

export const llmAnalyticsProviderKeysRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LLMProviderKeyApi> => {
    return apiMutator<LLMProviderKeyApi>(getLlmAnalyticsProviderKeysRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsProviderKeysUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/`
}

export const llmAnalyticsProviderKeysUpdate = async (
    projectId: string,
    id: string,
    lLMProviderKeyApi: NonReadonly<LLMProviderKeyApi>,
    options?: RequestInit
): Promise<LLMProviderKeyApi> => {
    return apiMutator<LLMProviderKeyApi>(getLlmAnalyticsProviderKeysUpdateUrl(projectId, id), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMProviderKeyApi),
    })
}

export const getLlmAnalyticsProviderKeysPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/`
}

export const llmAnalyticsProviderKeysPartialUpdate = async (
    projectId: string,
    id: string,
    patchedLLMProviderKeyApi?: NonReadonly<PatchedLLMProviderKeyApi>,
    options?: RequestInit
): Promise<LLMProviderKeyApi> => {
    return apiMutator<LLMProviderKeyApi>(getLlmAnalyticsProviderKeysPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLLMProviderKeyApi),
    })
}

export const getLlmAnalyticsProviderKeysDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/`
}

export const llmAnalyticsProviderKeysDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsProviderKeysDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsProviderKeysDependentConfigsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/dependent_configs/`
}

/**
 * Get evaluations using this key and alternative keys for replacement.
 */
export const llmAnalyticsProviderKeysDependentConfigsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ProviderKeyDependentConfigsApi> => {
    return apiMutator<ProviderKeyDependentConfigsApi>(
        getLlmAnalyticsProviderKeysDependentConfigsRetrieveUrl(projectId, id),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getLlmAnalyticsProviderKeysModelsListUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/models/`
}

/**
 * Models this provider key can run, as the model pickers list them. Scoped to the project in the URL, so a
 * page on a project other than the user's current one still lists its own keys' models.
 */
export const llmAnalyticsProviderKeysModelsList = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<LLMProxyModelInfoApi[]> => {
    return apiMutator<LLMProxyModelInfoApi[]>(getLlmAnalyticsProviderKeysModelsListUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsProviderKeysValidateCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/provider_keys/${id}/validate/`
}

export const llmAnalyticsProviderKeysValidateCreate = async (
    projectId: string,
    id: string,
    lLMProviderKeyApi: NonReadonly<LLMProviderKeyApi>,
    options?: RequestInit
): Promise<LLMProviderKeyApi> => {
    return apiMutator<LLMProviderKeyApi>(getLlmAnalyticsProviderKeysValidateCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMProviderKeyApi),
    })
}

export const getLlmAnalyticsReviewQueueItemsListUrl = (
    projectId: string,
    params?: LlmAnalyticsReviewQueueItemsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/review_queue_items/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/review_queue_items/`
}

export const llmAnalyticsReviewQueueItemsList = async (
    projectId: string,
    params?: LlmAnalyticsReviewQueueItemsListParams,
    options?: RequestInit
): Promise<PaginatedReviewQueueItemListApi> => {
    return apiMutator<PaginatedReviewQueueItemListApi>(getLlmAnalyticsReviewQueueItemsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsReviewQueueItemsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queue_items/`
}

export const llmAnalyticsReviewQueueItemsCreate = async (
    projectId: string,
    reviewQueueItemCreateApi: ReviewQueueItemCreateApi,
    options?: RequestInit
): Promise<ReviewQueueItemApi> => {
    return apiMutator<ReviewQueueItemApi>(getLlmAnalyticsReviewQueueItemsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(reviewQueueItemCreateApi),
    })
}

export const getLlmAnalyticsReviewQueueItemsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queue_items/${id}/`
}

export const llmAnalyticsReviewQueueItemsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ReviewQueueItemApi> => {
    return apiMutator<ReviewQueueItemApi>(getLlmAnalyticsReviewQueueItemsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsReviewQueueItemsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queue_items/${id}/`
}

export const llmAnalyticsReviewQueueItemsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedReviewQueueItemUpdateApi?: PatchedReviewQueueItemUpdateApi,
    options?: RequestInit
): Promise<ReviewQueueItemApi> => {
    return apiMutator<ReviewQueueItemApi>(getLlmAnalyticsReviewQueueItemsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedReviewQueueItemUpdateApi),
    })
}

export const getLlmAnalyticsReviewQueueItemsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queue_items/${id}/`
}

export const llmAnalyticsReviewQueueItemsDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsReviewQueueItemsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsReviewQueuesListUrl = (projectId: string, params?: LlmAnalyticsReviewQueuesListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/review_queues/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/review_queues/`
}

export const llmAnalyticsReviewQueuesList = async (
    projectId: string,
    params?: LlmAnalyticsReviewQueuesListParams,
    options?: RequestInit
): Promise<PaginatedReviewQueueListApi> => {
    return apiMutator<PaginatedReviewQueueListApi>(getLlmAnalyticsReviewQueuesListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsReviewQueuesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queues/`
}

export const llmAnalyticsReviewQueuesCreate = async (
    projectId: string,
    reviewQueueCreateApi: ReviewQueueCreateApi,
    options?: RequestInit
): Promise<ReviewQueueApi> => {
    return apiMutator<ReviewQueueApi>(getLlmAnalyticsReviewQueuesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(reviewQueueCreateApi),
    })
}

export const getLlmAnalyticsReviewQueuesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queues/${id}/`
}

export const llmAnalyticsReviewQueuesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ReviewQueueApi> => {
    return apiMutator<ReviewQueueApi>(getLlmAnalyticsReviewQueuesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsReviewQueuesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queues/${id}/`
}

export const llmAnalyticsReviewQueuesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedReviewQueueUpdateApi?: PatchedReviewQueueUpdateApi,
    options?: RequestInit
): Promise<ReviewQueueApi> => {
    return apiMutator<ReviewQueueApi>(getLlmAnalyticsReviewQueuesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedReviewQueueUpdateApi),
    })
}

export const getLlmAnalyticsReviewQueuesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/review_queues/${id}/`
}

export const llmAnalyticsReviewQueuesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsReviewQueuesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsScoreDefinitionsListUrl = (
    projectId: string,
    params?: LlmAnalyticsScoreDefinitionsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/score_definitions/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/score_definitions/`
}

export const llmAnalyticsScoreDefinitionsList = async (
    projectId: string,
    params?: LlmAnalyticsScoreDefinitionsListParams,
    options?: RequestInit
): Promise<PaginatedScoreDefinitionListApi> => {
    return apiMutator<PaginatedScoreDefinitionListApi>(getLlmAnalyticsScoreDefinitionsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsScoreDefinitionsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/`
}

export const llmAnalyticsScoreDefinitionsCreate = async (
    projectId: string,
    scoreDefinitionCreateApi: ScoreDefinitionCreateApi,
    options?: RequestInit
): Promise<ScoreDefinitionApi> => {
    return apiMutator<ScoreDefinitionApi>(getLlmAnalyticsScoreDefinitionsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(scoreDefinitionCreateApi),
    })
}

export const getLlmAnalyticsScoreDefinitionsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/`
}

export const llmAnalyticsScoreDefinitionsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ScoreDefinitionApi> => {
    return apiMutator<ScoreDefinitionApi>(getLlmAnalyticsScoreDefinitionsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsScoreDefinitionsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/`
}

export const llmAnalyticsScoreDefinitionsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedScoreDefinitionMetadataApi?: PatchedScoreDefinitionMetadataApi,
    options?: RequestInit
): Promise<ScoreDefinitionApi> => {
    return apiMutator<ScoreDefinitionApi>(getLlmAnalyticsScoreDefinitionsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedScoreDefinitionMetadataApi),
    })
}

export const getLlmAnalyticsScoreDefinitionsNewVersionCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/new_version/`
}

export const llmAnalyticsScoreDefinitionsNewVersionCreate = async (
    projectId: string,
    id: string,
    scoreDefinitionNewVersionApi: ScoreDefinitionNewVersionApi,
    options?: RequestInit
): Promise<ScoreDefinitionApi> => {
    return apiMutator<ScoreDefinitionApi>(getLlmAnalyticsScoreDefinitionsNewVersionCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(scoreDefinitionNewVersionApi),
    })
}

export const getLlmAnalyticsScoreDefinitionsVersionsListUrl = (
    projectId: string,
    id: string,
    params?: LlmAnalyticsScoreDefinitionsVersionsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/versions/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/versions/`
}

export const llmAnalyticsScoreDefinitionsVersionsList = async (
    projectId: string,
    id: string,
    params?: LlmAnalyticsScoreDefinitionsVersionsListParams,
    options?: RequestInit
): Promise<ScoreDefinitionVersionPageApi> => {
    return apiMutator<ScoreDefinitionVersionPageApi>(
        getLlmAnalyticsScoreDefinitionsVersionsListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getLlmAnalyticsScoreDefinitionsVersionsRetrieveUrl = (
    projectId: string,
    id: string,
    versionId: string
) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/${id}/versions/${versionId}/`
}

export const llmAnalyticsScoreDefinitionsVersionsRetrieve = async (
    projectId: string,
    id: string,
    versionId: string,
    options?: RequestInit
): Promise<ScoreDefinitionVersionApi> => {
    return apiMutator<ScoreDefinitionVersionApi>(
        getLlmAnalyticsScoreDefinitionsVersionsRetrieveUrl(projectId, id, versionId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getLlmAnalyticsScoreDefinitionsValidateCompositionCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/score_definitions/validate_composition/`
}

export const llmAnalyticsScoreDefinitionsValidateCompositionCreate = async (
    projectId: string,
    compositeValidationApi: CompositeValidationApi,
    options?: RequestInit
): Promise<CompositeValidationResponseApi> => {
    return apiMutator<CompositeValidationResponseApi>(
        getLlmAnalyticsScoreDefinitionsValidateCompositionCreateUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(compositeValidationApi),
        }
    )
}

export const getLlmAnalyticsSummarizationCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/summarization/`
}

/**
 *
 * Generate an AI-powered summary of an LLM trace or event.
 *
 * This endpoint analyzes the provided trace/event, generates a line-numbered text
 * representation, and uses an LLM to create a concise summary with line references.
 *
 * **Two ways to use this endpoint:**
 *
 * 1. **By ID (recommended):** Pass `trace_id` or `generation_id` with an optional `date_from`/`date_to`.
 *    The backend fetches the data automatically. `summarize_type` is inferred.
 * 2. **By data:** Pass the full trace/event data blob in `data` with `summarize_type`.
 *    This is how the frontend uses it.
 *
 * **Summary Format:**
 * - Title (concise, max 10 words)
 * - Mermaid flow diagram showing the main flow
 * - 3-10 summary bullets with line references
 * - "Interesting Notes" section for failures, successes, or unusual patterns
 * - Line references in [L45] or [L45-52] format pointing to relevant sections
 *
 * The response includes the structured summary, the text representation, and metadata.
 *
 */
export const llmAnalyticsSummarizationCreate = async (
    projectId: string,
    summarizeRequestApi?: SummarizeRequestApi,
    options?: RequestInit
): Promise<SummarizeResponseApi> => {
    return apiMutator<SummarizeResponseApi>(getLlmAnalyticsSummarizationCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(summarizeRequestApi),
    })
}

export const getLlmAnalyticsSummarizationBatchCheckCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/summarization/batch_check/`
}

/**
 *
 * Check which traces have cached summaries available.
 *
 * This endpoint allows batch checking of multiple trace IDs to see which ones
 * have cached summaries. Returns only the traces that have cached summaries
 * with their titles.
 *
 * **Use Cases:**
 * - Load cached summaries on session view load
 * - Avoid unnecessary LLM calls for already-summarized traces
 * - Display summary previews without generating new summaries
 *
 */
export const llmAnalyticsSummarizationBatchCheckCreate = async (
    projectId: string,
    batchCheckRequestApi: BatchCheckRequestApi,
    options?: RequestInit
): Promise<BatchCheckResponseApi> => {
    return apiMutator<BatchCheckResponseApi>(getLlmAnalyticsSummarizationBatchCheckCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(batchCheckRequestApi),
    })
}

export const getLlmAnalyticsTextReprCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/text_repr/`
}

/**
 *
 * Generate a human-readable text representation of an LLM trace event.
 *
 * This endpoint converts AI observability events ($ai_generation, $ai_span, $ai_embedding, or $ai_trace)
 * into formatted text representations suitable for display, logging, or analysis.
 *
 * **Supported Event Types:**
 * - `$ai_generation`: Individual LLM API calls with input/output messages
 * - `$ai_span`: Logical spans with state transitions
 * - `$ai_embedding`: Embedding generation events (text input → vector)
 * - `$ai_trace`: Full traces with hierarchical structure
 *
 * **Options:**
 * - `max_length`: Maximum character count (default: 2000000)
 * - `truncated`: Enable middle-content truncation within events (default: true)
 * - `truncate_buffer`: Characters at start/end when truncating (default: 1000)
 * - `include_markers`: Use interactive markers vs plain text indicators (default: true)
 *   - Frontend: set true for `<<<TRUNCATED|base64|...>>>` markers
 *   - Backend/LLM: set false for `... (X chars truncated) ...` text
 * - `collapsed`: Show summary vs full trace tree (default: false)
 * - `include_hierarchy`: Include tree structure for traces (default: true)
 * - `max_depth`: Maximum depth for hierarchical rendering (default: unlimited)
 * - `tools_collapse_threshold`: Number of tools before auto-collapsing list (default: 5)
 *   - Tool lists >5 items show `<<<TOOLS_EXPANDABLE|...>>>` marker for frontend
 *   - Or `[+] AVAILABLE TOOLS: N` for backend when `include_markers: false`
 * - `include_line_numbers`: Prefix each line with line number like L001:, L010: (default: false)
 *
 * **Use Cases:**
 * - Frontend display: `truncated: true, include_markers: true, include_line_numbers: true`
 * - Backend LLM context (summary): `truncated: true, include_markers: false, collapsed: true`
 * - Backend LLM context (full): `truncated: false`
 *
 * The response includes the formatted text and metadata about the rendering.
 *
 */
export const llmAnalyticsTextReprCreate = async (
    projectId: string,
    textReprRequestApi: TextReprRequestApi,
    options?: RequestInit
): Promise<TextReprResponseApi> => {
    return apiMutator<TextReprResponseApi>(getLlmAnalyticsTextReprCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(textReprRequestApi),
    })
}

export const getLlmAnalyticsTraceReviewsListUrl = (projectId: string, params?: LlmAnalyticsTraceReviewsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_analytics/trace_reviews/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_analytics/trace_reviews/`
}

export const llmAnalyticsTraceReviewsList = async (
    projectId: string,
    params?: LlmAnalyticsTraceReviewsListParams,
    options?: RequestInit
): Promise<PaginatedTraceReviewListApi> => {
    return apiMutator<PaginatedTraceReviewListApi>(getLlmAnalyticsTraceReviewsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsTraceReviewsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/trace_reviews/`
}

export const llmAnalyticsTraceReviewsCreate = async (
    projectId: string,
    traceReviewCreateApi: TraceReviewCreateApi,
    options?: RequestInit
): Promise<TraceReviewApi> => {
    return apiMutator<TraceReviewApi>(getLlmAnalyticsTraceReviewsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(traceReviewCreateApi),
    })
}

export const getLlmAnalyticsTraceReviewsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/trace_reviews/${id}/`
}

export const llmAnalyticsTraceReviewsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<TraceReviewApi> => {
    return apiMutator<TraceReviewApi>(getLlmAnalyticsTraceReviewsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getLlmAnalyticsTraceReviewsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/trace_reviews/${id}/`
}

export const llmAnalyticsTraceReviewsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedTraceReviewUpdateApi?: PatchedTraceReviewUpdateApi,
    options?: RequestInit
): Promise<TraceReviewApi> => {
    return apiMutator<TraceReviewApi>(getLlmAnalyticsTraceReviewsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedTraceReviewUpdateApi),
    })
}

export const getLlmAnalyticsTraceReviewsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/llm_analytics/trace_reviews/${id}/`
}

export const llmAnalyticsTraceReviewsDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmAnalyticsTraceReviewsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmAnalyticsTranslateCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_analytics/translate/`
}

/**
 * Translate text to target language.
 */
export const llmAnalyticsTranslateCreate = async (
    projectId: string,
    translateRequestApi: TranslateRequestApi,
    options?: RequestInit
): Promise<LlmAnalyticsTranslateCreate200> => {
    return apiMutator<LlmAnalyticsTranslateCreate200>(getLlmAnalyticsTranslateCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(translateRequestApi),
    })
}

export const getLlmPromptsListUrl = (projectId: string, params?: LlmPromptsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_prompts/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_prompts/`
}

export const llmPromptsList = async (
    projectId: string,
    params?: LlmPromptsListParams,
    options?: RequestInit
): Promise<PaginatedLLMPromptListListApi> => {
    return apiMutator<PaginatedLLMPromptListListApi>(getLlmPromptsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmPromptsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/llm_prompts/`
}

export const llmPromptsCreate = async (
    projectId: string,
    lLMPromptApi: NonReadonly<LLMPromptApi>,
    options?: RequestInit
): Promise<LLMPromptApi> => {
    return apiMutator<LLMPromptApi>(getLlmPromptsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMPromptApi),
    })
}

export const getLlmPromptsNameRetrieveUrl = (
    projectId: string,
    promptName: string,
    params?: LlmPromptsNameRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_prompts/name/${promptName}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_prompts/name/${promptName}/`
}

export const llmPromptsNameRetrieve = async (
    projectId: string,
    promptName: string,
    params?: LlmPromptsNameRetrieveParams,
    options?: RequestInit
): Promise<LLMPromptPublicApi> => {
    return apiMutator<LLMPromptPublicApi>(getLlmPromptsNameRetrieveUrl(projectId, promptName, params), {
        ...options,
        method: 'GET',
    })
}

export const getLlmPromptsNamePartialUpdateUrl = (projectId: string, promptName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/`
}

export const llmPromptsNamePartialUpdate = async (
    projectId: string,
    promptName: string,
    patchedLLMPromptPublishApi?: PatchedLLMPromptPublishApi,
    options?: RequestInit
): Promise<LLMPromptApi> => {
    return apiMutator<LLMPromptApi>(getLlmPromptsNamePartialUpdateUrl(projectId, promptName), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedLLMPromptPublishApi),
    })
}

export const getLlmPromptsNameArchiveCreateUrl = (projectId: string, promptName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/archive/`
}

export const llmPromptsNameArchiveCreate = async (
    projectId: string,
    promptName: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmPromptsNameArchiveCreateUrl(projectId, promptName), {
        ...options,
        method: 'POST',
    })
}

export const getLlmPromptsNameDuplicateCreateUrl = (projectId: string, promptName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/duplicate/`
}

export const llmPromptsNameDuplicateCreate = async (
    projectId: string,
    promptName: string,
    lLMPromptDuplicateApi: LLMPromptDuplicateApi,
    options?: RequestInit
): Promise<LLMPromptApi> => {
    return apiMutator<LLMPromptApi>(getLlmPromptsNameDuplicateCreateUrl(projectId, promptName), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMPromptDuplicateApi),
    })
}

export const getLlmPromptsNameLabelsUpdateUrl = (projectId: string, promptName: string, labelName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/labels/${labelName}/`
}

export const llmPromptsNameLabelsUpdate = async (
    projectId: string,
    promptName: string,
    labelName: string,
    lLMPromptSetLabelApi: LLMPromptSetLabelApi,
    options?: RequestInit
): Promise<LLMPromptLabelApi> => {
    return apiMutator<LLMPromptLabelApi>(getLlmPromptsNameLabelsUpdateUrl(projectId, promptName, labelName), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(lLMPromptSetLabelApi),
    })
}

export const getLlmPromptsNameLabelsDestroyUrl = (projectId: string, promptName: string, labelName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/labels/${labelName}/`
}

export const llmPromptsNameLabelsDestroy = async (
    projectId: string,
    promptName: string,
    labelName: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getLlmPromptsNameLabelsDestroyUrl(projectId, promptName, labelName), {
        ...options,
        method: 'DELETE',
    })
}

export const getLlmPromptsNameUnarchiveCreateUrl = (projectId: string, promptName: string) => {
    return `/api/projects/${projectId}/llm_prompts/name/${promptName}/unarchive/`
}

export const llmPromptsNameUnarchiveCreate = async (
    projectId: string,
    promptName: string,
    options?: RequestInit
): Promise<LLMPromptApi> => {
    return apiMutator<LLMPromptApi>(getLlmPromptsNameUnarchiveCreateUrl(projectId, promptName), {
        ...options,
        method: 'POST',
    })
}

export const getLlmPromptsResolveNameRetrieveUrl = (
    projectId: string,
    promptName: string,
    params?: LlmPromptsResolveNameRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/llm_prompts/resolve/name/${promptName}/?${stringifiedParams}`
        : `/api/projects/${projectId}/llm_prompts/resolve/name/${promptName}/`
}

export const llmPromptsResolveNameRetrieve = async (
    projectId: string,
    promptName: string,
    params?: LlmPromptsResolveNameRetrieveParams,
    options?: RequestInit
): Promise<LLMPromptResolveResponseApi> => {
    return apiMutator<LLMPromptResolveResponseApi>(getLlmPromptsResolveNameRetrieveUrl(projectId, promptName, params), {
        ...options,
        method: 'GET',
    })
}
