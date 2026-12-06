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
    AEOBrandApi,
    AEOBrandCreateRequestApi,
    AEOBrandDetailApi,
    AEOCompetitorCandidateApi,
    AEOEngineSettingApi,
    AEOKeywordApi,
    AEOKeywordCreateRequestApi,
    AEOKeywordCreateResultApi,
    AEOKeywordModifierReportApi,
    AEOKeywordReportApi,
    AEOKeywordSuggestRequestApi,
    AEOKeywordSuggestionJobApi,
    AEOLastRunApi,
    AEOPromptApi,
    AEOPromptBulkImportRequestApi,
    AEOPromptBulkSetTopicRequestApi,
    AEOPromptCheckApi,
    AEOPromptImportResultApi,
    AEOPromptSetHeadToHeadPromptsApi,
    AEOPromptSetMoversApi,
    AEOPromptSetOverviewApi,
    AEOPromptSetRankingsApi,
    AEOPromptSetSearchDetailApi,
    AEOPromptSetTopicBrandPromptsApi,
    AEOPromptStatsApi,
    AEOPromptSuggestRequestApi,
    AEOPromptSuggestionJobApi,
    AEOPromptTopicApi,
    AEOPromptTopicChangeApi,
    AEOPromptTopicMergeRequestApi,
    AEOPromptTopicRemoveRequestApi,
    AEOPromptTopicRenameRequestApi,
    AEOPromptVersionApi,
    AEOSetupContextApi,
    AEOSetupJobApi,
    AEOSetupRequestApi,
    AEOVisibilityDashboardApi,
    AchievementsListResponseApi,
    AcknowledgeCelebrationRequestApi,
    AcknowledgeCelebrationResponseApi,
    AeoBrandsCompetitorCandidatesParams,
    AeoBrandsDetailParams,
    AeoBrandsListParams,
    AeoKeywordsModifiersParams,
    AeoKeywordsReportParams,
    AeoPromptsChecksParams,
    AeoPromptsCitationsParams,
    AeoPromptsHeadToHeadPromptsParams,
    AeoPromptsListParams,
    AeoPromptsMoversParams,
    AeoPromptsOverviewParams,
    AeoPromptsRankingsParams,
    AeoPromptsSearchDetailParams,
    AeoPromptsTopicBrandPromptsParams,
    ApplyPathCleaningSuggestionResponseApi,
    ContentAutopilotExportResponseApi,
    ContentAutopilotOpportunityApi,
    ContentAutopilotOpportunityDraftRequestApi,
    ContentAutopilotOpportunityRefreshRequestApi,
    ContentAutopilotProposalApi,
    ContentAutopilotProposalEditRequestApi,
    ContentAutopilotRunApi,
    ContentAutopilotRunStartRequestApi,
    ContentAutopilotSiteDiscoveryRequestApi,
    ContentAutopilotSiteDiscoveryResponseApi,
    ContentAutopilotSiteProfileApi,
    GeneratePathCleaningSuggestionResponseApi,
    HeatmapCapturePagesApi,
    HeatmapCaptureRequestApi,
    HeatmapCaptureSettingsApi,
    HeatmapEventsResponseApi,
    HeatmapPreflightRequestApi,
    HeatmapPreflightResponseApi,
    HeatmapPrewarmRequestApi,
    HeatmapScreenshotHistoryCaptureResponseApi,
    HeatmapScreenshotHistoryResponseApi,
    HeatmapScreenshotResponseApi,
    HeatmapScreenshotSettingsApi,
    HeatmapScreenshotsContentRetrieveParams,
    HeatmapsEventsRetrieveParams,
    HeatmapsListParams,
    HeatmapsResponseApi,
    LlmsTxtFetchRequestApi,
    LlmsTxtFetchResponseApi,
    PaginatedAEOBrandListApi,
    PaginatedAEOPromptCheckListApi,
    PaginatedAEOPromptCitationListApi,
    PaginatedAEOPromptListApi,
    PaginatedContentAutopilotOpportunityListApi,
    PaginatedContentAutopilotProposalListListApi,
    PaginatedContentAutopilotRunListApi,
    PaginatedContentAutopilotSiteProfileListApi,
    PaginatedWebAnalyticsFilterPresetListApi,
    PatchedAEOBrandUpdateRequestApi,
    PatchedAEOEngineSettingUpdateRequestApi,
    PatchedAEOPromptUpdateRequestApi,
    PatchedContentAutopilotSiteProfileApi,
    PatchedHeatmapCaptureSettingsRequestApi,
    PatchedHeatmapScreenshotSettingsRequestApi,
    PatchedSavedHeatmapRequestApi,
    PatchedWebAnalyticsFilterPresetApi,
    PreviewPathCleaningSuggestionResponseApi,
    RecordInteractionRequestApi,
    RecordInteractionResponseApi,
    RecordVisitRequestApi,
    RecordVisitResponseApi,
    SavedHeatmapCaptureRequestApi,
    SavedHeatmapListResponseApi,
    SavedHeatmapRequestApi,
    SavedListParams,
    SavedScreenshotHistoryContentRetrieveParams,
    WebAnalyticsBotRuleApi,
    WebAnalyticsContentAutopilotOpportunitiesListParams,
    WebAnalyticsContentAutopilotProfilesListParams,
    WebAnalyticsContentAutopilotProposalsListParams,
    WebAnalyticsContentAutopilotRunsListParams,
    WebAnalyticsFilterPresetApi,
    WebAnalyticsFilterPresetsListParams,
    WebAnalyticsRecapParams,
    WebAnalyticsRecapResponseApi,
    WebAnalyticsUserPreferencesApi,
    WebAnalyticsWeeklyDigestParams,
    WeeklyDigestResponseApi,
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

export const getAeoBrandsListUrl = (projectId: string, params?: AeoBrandsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_brands/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_brands/`
}

/**
 * Lists the project's brand catalog by domain: the project itself, competitors, publishers and domains nobody has labeled yet. Each daily run adds the domains its answers cited for the first time.
 * @summary List AEO brands
 */
export const aeoBrandsList = async (
    projectId: string,
    params?: AeoBrandsListParams,
    options?: RequestInit
): Promise<PaginatedAEOBrandListApi> => {
    return apiMutator<PaginatedAEOBrandListApi>(getAeoBrandsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoBrandsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_brands/`
}

/**
 * Adds a brand to the project's brand catalog by domain, confirmed. Add the project's own site with kind 'own' before the first daily run: only own brands count as the project in citations and mentions, and the run skips a project without one. Returns 400 when the catalog already has the domain; update that brand instead.
 * @summary Add an AEO brand
 */
export const aeoBrandsCreate = async (
    projectId: string,
    aEOBrandCreateRequestApi: AEOBrandCreateRequestApi,
    options?: RequestInit
): Promise<AEOBrandApi> => {
    return apiMutator<AEOBrandApi>(getAeoBrandsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOBrandCreateRequestApi),
    })
}

export const getAeoBrandsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_brands/${id}/`
}

/**
 * Gets one brand from the project's brand catalog.
 * @summary Get an AEO brand
 */
export const aeoBrandsRetrieve = async (projectId: string, id: string, options?: RequestInit): Promise<AEOBrandApi> => {
    return apiMutator<AEOBrandApi>(getAeoBrandsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoBrandsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_brands/${id}/`
}

/**
 * Renames, relabels, confirms or ignores a brand, or replaces its other names. The daily run keeps these edits; it only adds newly cited domains.
 * @summary Update an AEO brand
 */
export const aeoBrandsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedAEOBrandUpdateRequestApi?: PatchedAEOBrandUpdateRequestApi,
    options?: RequestInit
): Promise<AEOBrandApi> => {
    return apiMutator<AEOBrandApi>(getAeoBrandsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedAEOBrandUpdateRequestApi),
    })
}

export const getAeoBrandsDetailUrl = (projectId: string, id: string, params?: AeoBrandsDetailParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_brands/${id}/detail/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_brands/${id}/detail/`
}

/**
 * Gets one catalog brand as AI answers treated it from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, against the window of the same length before: its visibility, citation rate, average citation position and positive share, the prompts whose answers name or cite it, the sites and pages those answers cite, how they speak about it with example sentences, and the web searches they ran. An own brand counts with every own brand, as on the rankings. Pass the 'branded', 'engine' and 'topic' values of the rankings so the counts match them. Returns 404 for a brand outside the project's catalog.
 * @summary Get what AI answers say about an AEO brand
 */
export const aeoBrandsDetail = async (
    projectId: string,
    id: string,
    params?: AeoBrandsDetailParams,
    options?: RequestInit
): Promise<AEOBrandDetailApi> => {
    return apiMutator<AEOBrandDetailApi>(getAeoBrandsDetailUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoBrandsCompetitorCandidatesUrl = (
    projectId: string,
    params?: AeoBrandsCompetitorCandidatesParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_brands/competitor_candidates/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_brands/competitor_candidates/`
}

/**
 * Lists suggested brands that are likely competitors, from the answers of the last 7 days. A brand is a candidate when answers to non-branded prompts both name it and cite its domain. Brands that are the project's own, confirmed or ignored are left out. Brands already labeled competitors, such as the ones setup found, come first; within each group the list is ordered by the smaller of the two counts, highest first. Nothing is saved: confirm a candidate as a competitor or ignore it with aeo_brands_partial_update.
 * @summary List likely AEO competitors
 */
export const aeoBrandsCompetitorCandidates = async (
    projectId: string,
    params?: AeoBrandsCompetitorCandidatesParams,
    options?: RequestInit
): Promise<AEOCompetitorCandidateApi[]> => {
    return apiMutator<AEOCompetitorCandidateApi[]>(getAeoBrandsCompetitorCandidatesUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoEnginesListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_engines/`
}

/**
 * Lists every answer engine the product can run, in display order, with whether the project runs it and how often. The no-search engines answer from training data alone and start off.
 * @summary List AEO answer engines
 */
export const aeoEnginesList = async (projectId: string, options?: RequestInit): Promise<AEOEngineSettingApi[]> => {
    return apiMutator<AEOEngineSettingApi[]>(getAeoEnginesListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoEnginesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_engines/${id}/`
}

/**
 * Turns an answer engine on or off for the project, or sets how often it checks each prompt. The next daily run uses the change. Each check on an engine is a paid model call.
 * @summary Update an AEO answer engine
 */
export const aeoEnginesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedAEOEngineSettingUpdateRequestApi?: PatchedAEOEngineSettingUpdateRequestApi,
    options?: RequestInit
): Promise<AEOEngineSettingApi> => {
    return apiMutator<AEOEngineSettingApi>(getAeoEnginesPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedAEOEngineSettingUpdateRequestApi),
    })
}

export const getAeoEnginesLastRunUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_engines/last_run/`
}

/**
 * Gets when the project's latest run finished, so a report can say how fresh its counts are. Read with the engine list, which says how often each engine runs.
 * @summary Get when the AEO engines last ran
 */
export const aeoEnginesLastRun = async (projectId: string, options?: RequestInit): Promise<AEOLastRunApi> => {
    return apiMutator<AEOLastRunApi>(getAeoEnginesLastRunUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoKeywordsListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_keywords/`
}

/**
 * Lists the project's keyword list, by keyword. The list holds at most 200 keywords, so it is never paged.
 * @summary List AEO keywords
 */
export const aeoKeywordsList = async (projectId: string, options?: RequestInit): Promise<AEOKeywordApi[]> => {
    return apiMutator<AEOKeywordApi[]>(getAeoKeywordsListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoKeywordsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_keywords/`
}

/**
 * Adds keywords to the project's keyword list. Send many at once. Blank entries and keywords already in the list are skipped and counted. Fails with 400 when the new keywords would take the list past 200.
 * @summary Add AEO keywords
 */
export const aeoKeywordsCreate = async (
    projectId: string,
    aEOKeywordCreateRequestApi: AEOKeywordCreateRequestApi,
    options?: RequestInit
): Promise<AEOKeywordCreateResultApi> => {
    return apiMutator<AEOKeywordCreateResultApi>(getAeoKeywordsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOKeywordCreateRequestApi),
    })
}

export const getAeoKeywordsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_keywords/${id}/`
}

/**
 * Gets one keyword from the project's keyword list.
 * @summary Get an AEO keyword
 */
export const aeoKeywordsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AEOKeywordApi> => {
    return apiMutator<AEOKeywordApi>(getAeoKeywordsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoKeywordsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_keywords/${id}/`
}

/**
 * Removes a keyword from the project's keyword list. Checks are not changed, so adding it back restores its report.
 * @summary Remove an AEO keyword
 */
export const aeoKeywordsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getAeoKeywordsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getAeoKeywordsModifiersUrl = (projectId: string, params?: AeoKeywordsModifiersParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_keywords/modifiers/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_keywords/modifiers/`
}

/**
 * Gets the words and two-word phrases the engines added to their web searches beyond the prompt from 'date_from' to 'date_to' (default the last 7 days), such as years, 'pricing', 'vs' or 'site:'. They show the content the engines look for. Each modifier has a kind, how many answers used it, the citation rate in those answers against the baseline, the engines that used it and example searches. Pass 'keyword' to only count answers whose searches contain it, and 'branded', 'engine' or 'topic' to count only the answers to branded or non-branded prompts, of one answer engine, or of one topic.
 * @summary Get AEO search modifiers
 */
export const aeoKeywordsModifiers = async (
    projectId: string,
    params?: AeoKeywordsModifiersParams,
    options?: RequestInit
): Promise<AEOKeywordModifierReportApi> => {
    return apiMutator<AEOKeywordModifierReportApi>(getAeoKeywordsModifiersUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoKeywordsReportUrl = (projectId: string, params?: AeoKeywordsReportParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_keywords/report/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_keywords/report/`
}

/**
 * Gets one row per keyword from 'date_from' to 'date_to' (default the last 7 days) in the project's timezone: how many prompts contain it and how those answers mention and cite the project, how often the engines searched for it and the citation rate in those answers, and how often answers use it, with the brand-mention rate, citation position and how early the brand is named in those answers. All rates are over answered checks. A keyword matches as a phrase, case ignored. Pass 'branded', 'engine' or 'topic' to count only the answers to branded or non-branded prompts, of one answer engine, or of one topic.
 * @summary Get the AEO keyword report
 */
export const aeoKeywordsReport = async (
    projectId: string,
    params?: AeoKeywordsReportParams,
    options?: RequestInit
): Promise<AEOKeywordReportApi> => {
    return apiMutator<AEOKeywordReportApi>(getAeoKeywordsReportUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoKeywordsSuggestUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_keywords/suggest/`
}

/**
 * Suggests keywords to add to the project's keyword list. Requires AI data processing approved for the organization. PostHog ranks keywords from the site, the project's tracked prompts and topics, and the web searches the engines ran while answering them, and gives a reason for each. PostHog has no search-volume data: each suggestion only carries how many recent answers searched for it. Nothing is saved: add the keywords you keep with aeo_keywords create. Keywords already in the list and keywords that name the brand are left out. Fails with 400 when the list already holds 200 keywords. Returns a pending job right away; poll GET aeo_keywords/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO keywords
 */
export const aeoKeywordsSuggest = async (
    projectId: string,
    aEOKeywordSuggestRequestApi: AEOKeywordSuggestRequestApi,
    options?: RequestInit
): Promise<AEOKeywordSuggestionJobApi> => {
    return apiMutator<AEOKeywordSuggestionJobApi>(getAeoKeywordsSuggestUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOKeywordSuggestRequestApi),
    })
}

export const getAeoKeywordsSuggestionRetrieveUrl = (projectId: string, jobId: string) => {
    return `/api/projects/${projectId}/aeo_keywords/suggest/${jobId}/`
}

/**
 * Gets a keyword suggestion job started with POST aeo_keywords/suggest/. status is pending while PostHog works, then completed with the suggestions or failed with an error. Jobs expire an hour after their last update.
 * @summary Get AEO keyword suggestions
 */
export const aeoKeywordsSuggestionRetrieve = async (
    projectId: string,
    jobId: string,
    options?: RequestInit
): Promise<AEOKeywordSuggestionJobApi> => {
    return apiMutator<AEOKeywordSuggestionJobApi>(getAeoKeywordsSuggestionRetrieveUrl(projectId, jobId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsListUrl = (projectId: string, params?: AeoPromptsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/`
}

/**
 * Lists the project's AEO prompt set, ordered by topic and then rank, one page at a time. Filter by topic, by on/off state, by whether the prompt names the brand, to the prompts that need improvement, by coverage (who the answers named, such as 'competitors_only' for a competitor named and the own brand not) or by one named brand, over 'date_from' to 'date_to' and optionally one 'engine'. Archived prompts are left out unless include_archived is true. Each prompt carries its latest check per answer engine, and with include_brand_coverage the tracked brands its answers in the window named.
 * @summary List AEO prompts
 */
export const aeoPromptsList = async (
    projectId: string,
    params?: AeoPromptsListParams,
    options?: RequestInit
): Promise<PaginatedAEOPromptListApi> => {
    return apiMutator<PaginatedAEOPromptListApi>(getAeoPromptsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/`
}

/**
 * Gets one prompt from the project's AEO prompt set, archived ones included, with its latest check per answer engine.
 * @summary Get an AEO prompt
 */
export const aeoPromptsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AEOPromptApi> => {
    return apiMutator<AEOPromptApi>(getAeoPromptsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/`
}

/**
 * Turns a prompt on or off, changes its topic, archives or restores it, or changes its text. A text change adds the next version and makes it current, and current_version moves back to an earlier one. The prompt keeps its id, and past checks are always kept.
 * @summary Update an AEO prompt
 */
export const aeoPromptsPartialUpdate = async (
    projectId: string,
    id: string,
    patchedAEOPromptUpdateRequestApi?: PatchedAEOPromptUpdateRequestApi,
    options?: RequestInit
): Promise<AEOPromptApi> => {
    return apiMutator<AEOPromptApi>(getAeoPromptsPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedAEOPromptUpdateRequestApi),
    })
}

export const getAeoPromptsDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/`
}

/**
 * Archives a prompt: it is turned off and never runs again. Nothing is deleted, and its versions and checks are kept. Restore it with a PATCH of archived=false.
 * @summary Archive an AEO prompt
 */
export const aeoPromptsDestroy = async (projectId: string, id: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getAeoPromptsDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getAeoPromptsChecksUrl = (projectId: string, id: string, params?: AeoPromptsChecksParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/${id}/checks/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/${id}/checks/`
}

/**
 * Lists every check of one prompt, newest first, one page at a time. Filter by engine, by prompt version, or with since to see only checks from a point in time on. Each check has the start of the engine's answer, the URLs it cited, the searches it ran and the prompt version it ran. Get one check to read its whole answer.
 * @summary List an AEO prompt's checks
 */
export const aeoPromptsChecks = async (
    projectId: string,
    id: string,
    params?: AeoPromptsChecksParams,
    options?: RequestInit
): Promise<PaginatedAEOPromptCheckListApi> => {
    return apiMutator<PaginatedAEOPromptCheckListApi>(getAeoPromptsChecksUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsCheckRetrieveUrl = (projectId: string, id: string, checkId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/checks/${checkId}/`
}

/**
 * Gets one check of a prompt with the engine's whole answer in answer_text, the URLs it cited and the searches it ran.
 * @summary Get one check of an AEO prompt
 */
export const aeoPromptsCheckRetrieve = async (
    projectId: string,
    id: string,
    checkId: string,
    options?: RequestInit
): Promise<AEOPromptCheckApi> => {
    return apiMutator<AEOPromptCheckApi>(getAeoPromptsCheckRetrieveUrl(projectId, id, checkId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsStatsUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/stats/`
}

/**
 * Gets citation and brand-mention totals per answer engine for one prompt, plus, for the last 30 days in the project's timezone, per-day counts, which engines cite which domains, brand sentiment per engine, and the words of the web searches the engines ran.
 * @summary Get an AEO prompt's citation stats
 */
export const aeoPromptsStats = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AEOPromptStatsApi> => {
    return apiMutator<AEOPromptStatsApi>(getAeoPromptsStatsUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsVersionsUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_prompts/${id}/versions/`
}

/**
 * Lists every version of a prompt's text, newest first. A text edit adds a version, and one of them is current.
 * @summary List an AEO prompt's versions
 */
export const aeoPromptsVersions = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AEOPromptVersionApi[]> => {
    return apiMutator<AEOPromptVersionApi[]>(getAeoPromptsVersionsUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsBulkImportUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/bulk_import/`
}

/**
 * Adds prompts to the project's AEO prompt set, or updates the topic and visibility of prompts that already exist. Existing prompts keep their active state. Prompts whose text matches an archived prompt are skipped. New prompts are saved turned on, so an import that would take the project past its max_active_prompts (see GET aeo_setup/context/) is refused whole with a 400 that says how many more fit, and nothing is saved.
 * @summary Import AEO prompts
 */
export const aeoPromptsBulkImport = async (
    projectId: string,
    aEOPromptBulkImportRequestApi: AEOPromptBulkImportRequestApi,
    options?: RequestInit
): Promise<AEOPromptImportResultApi> => {
    return apiMutator<AEOPromptImportResultApi>(getAeoPromptsBulkImportUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptBulkImportRequestApi),
    })
}

export const getAeoPromptsBulkSetTopicUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/bulk_set_topic/`
}

/**
 * Sets one topic on the chosen prompts, or removes their topic. Their past checks keep the topic they ran with, as when one prompt's topic changes. Prompt versions don't change. Nothing is saved when a prompt is missing or archived.
 * @summary Set the topic of several AEO prompts
 */
export const aeoPromptsBulkSetTopic = async (
    projectId: string,
    aEOPromptBulkSetTopicRequestApi: AEOPromptBulkSetTopicRequestApi,
    options?: RequestInit
): Promise<AEOPromptTopicChangeApi> => {
    return apiMutator<AEOPromptTopicChangeApi>(getAeoPromptsBulkSetTopicUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptBulkSetTopicRequestApi),
    })
}

export const getAeoPromptsCitationsUrl = (projectId: string, params?: AeoPromptsCitationsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/citations/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/citations/`
}

/**
 * Lists the answered web-search checks across the whole prompt set that cited one URL, cited a page on one domain, or ran one web search, from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, newest first, one page at a time. Pass exactly one of url, domain or search. Each row has the prompt as it ran, whether the answer cited or mentioned the project, the URLs it cited and the searches it ran. Use it to see which prompts and answers sit behind a domain, page or search from the overview or the rankings, with the same 'date_from', 'date_to', 'branded', 'engine' and 'topic' values.
 * @summary List the answers behind a cited page, site or search
 */
export const aeoPromptsCitations = async (
    projectId: string,
    params?: AeoPromptsCitationsParams,
    options?: RequestInit
): Promise<PaginatedAEOPromptCitationListApi> => {
    return apiMutator<PaginatedAEOPromptCitationListApi>(getAeoPromptsCitationsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsCreateDashboardUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/create_dashboard/`
}

/**
 * Creates a dashboard named 'AI visibility weekly' with SQL insights over the citation checks of non-branded prompts: visibility and citation rate for the last 7 complete days against the 7 before, visibility per topic, the pages to watch per topic, and an 8-week trend. The queries read the brand catalog when they run, so they follow catalog edits. Each call creates a new dashboard. Subscribe to it with the subscriptions API to get it weekly in Slack or email.
 * @summary Create the AI visibility weekly dashboard
 */
export const aeoPromptsCreateDashboard = async (
    projectId: string,
    options?: RequestInit
): Promise<AEOVisibilityDashboardApi> => {
    return apiMutator<AEOVisibilityDashboardApi>(getAeoPromptsCreateDashboardUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getAeoPromptsHeadToHeadPromptsUrl = (projectId: string, params: AeoPromptsHeadToHeadPromptsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/head_to_head_prompts/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/head_to_head_prompts/`
}

/**
 * Lists the prompts of one topic from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone whose answers name both the project's brand and one competitor, each with how many of those shared answers name the project first. It is the detail behind one topic of a competitor's 'head_to_head' in the rankings: pass that ranking's 'date_from', 'date_to', 'branded', 'engine' and 'current_prompts' values, the topic in 'topic' and the competitor's domain in 'brand'.
 * @summary Compare the project with one competitor across a topic's prompts
 */
export const aeoPromptsHeadToHeadPrompts = async (
    projectId: string,
    params: AeoPromptsHeadToHeadPromptsParams,
    options?: RequestInit
): Promise<AEOPromptSetHeadToHeadPromptsApi> => {
    return apiMutator<AEOPromptSetHeadToHeadPromptsApi>(getAeoPromptsHeadToHeadPromptsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsMoversUrl = (projectId: string, params?: AeoPromptsMoversParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/movers/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/movers/`
}

/**
 * Gets the tracked prompts and the pages on the project's own domains that gained and lost the most visibility between 'date_from' and 'date_to' (default the last 30 days) in the project's timezone and the range of the same length before it. A prompt is ranked by the change in its mention rate, the share of its answers that name the brand, and a page by the change in its citation rate, the share of all answers that cite it. A prompt needs at least 3 answers in each window, and archived prompts are left out. Counts cover web-search checks. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get the AEO prompts and pages that moved most
 */
export const aeoPromptsMovers = async (
    projectId: string,
    params?: AeoPromptsMoversParams,
    options?: RequestInit
): Promise<AEOPromptSetMoversApi> => {
    return apiMutator<AEOPromptSetMoversApi>(getAeoPromptsMoversUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsOverviewUrl = (projectId: string, params?: AeoPromptsOverviewParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/overview/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/overview/`
}

/**
 * Gets an overview of the project's whole AEO prompt set from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone: how many prompts are tracked, how many checks ran, the citation rate and the brand-mention rate, the same counts for the window of the same length before it, the current window split per answer engine (Claude, ChatGPT/OpenAI, Exa) and per topic, and the domains the engines cited most. Those counts cover web-search checks; a prompt's own stats split every engine, no-search ones included. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get the AEO prompt set overview
 */
export const aeoPromptsOverview = async (
    projectId: string,
    params?: AeoPromptsOverviewParams,
    options?: RequestInit
): Promise<AEOPromptSetOverviewApi> => {
    return apiMutator<AEOPromptSetOverviewApi>(getAeoPromptsOverviewUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsRankingsUrl = (projectId: string, params?: AeoPromptsRankingsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/rankings/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/rankings/`
}

/**
 * Gets how often AI answers named the project against its competitors from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, with the same share for the window before, a daily series, and the domains and pages the engines cited most. Competitors are derived from the cited domains. Pass 'branded' to count only the checks whose prompt names the brand, or only the ones whose prompt does not, 'engine' to count one answer engine, and 'topic' to count one topic.
 * @summary Get AEO brand rankings
 */
export const aeoPromptsRankings = async (
    projectId: string,
    params?: AeoPromptsRankingsParams,
    options?: RequestInit
): Promise<AEOPromptSetRankingsApi> => {
    return apiMutator<AEOPromptSetRankingsApi>(getAeoPromptsRankingsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsSearchDetailUrl = (projectId: string, params: AeoPromptsSearchDetailParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/search_detail/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/search_detail/`
}

/**
 * Gets one web search the engines ran from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone: how many answers and prompts ran it, the domains those answers cited with their share and the rank of the project's own domain, the other searches the same answers ran, the tracked keywords it contains, and the prompts that ran it most. Citations are stored per answer, not per search, so a domain may come from another search of the same answer. Pass the 'branded', 'engine' and 'topic' values of the overview so the counts match it.
 * @summary Get what one AEO web search tells
 */
export const aeoPromptsSearchDetail = async (
    projectId: string,
    params: AeoPromptsSearchDetailParams,
    options?: RequestInit
): Promise<AEOPromptSetSearchDetailApi> => {
    return apiMutator<AEOPromptSetSearchDetailApi>(getAeoPromptsSearchDetailUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsSuggestUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/suggest/`
}

/**
 * Suggests prompts to track for a site. Requires AI data processing approved for the organization. PostHog reads the site with web search and writes questions a buyer would ask an AI assistant, each labeled with a topic, a circle, a funnel stage and whether it names the brand. Nothing is saved: import the prompts you keep with bulk_import. Prompts the project already tracks are left out. Returns a pending job right away; poll GET aeo_prompts/suggest/<id>/ until it completes, which takes up to a few minutes.
 * @summary Suggest AEO prompts
 */
export const aeoPromptsSuggest = async (
    projectId: string,
    aEOPromptSuggestRequestApi: AEOPromptSuggestRequestApi,
    options?: RequestInit
): Promise<AEOPromptSuggestionJobApi> => {
    return apiMutator<AEOPromptSuggestionJobApi>(getAeoPromptsSuggestUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptSuggestRequestApi),
    })
}

export const getAeoPromptsSuggestionRetrieveUrl = (projectId: string, jobId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/suggest/${jobId}/`
}

/**
 * Gets a prompt suggestion job started with POST aeo_prompts/suggest/. status is pending while PostHog works, then completed with the suggestions or failed with an error. Jobs expire an hour after their last update.
 * @summary Get AEO prompt suggestions
 */
export const aeoPromptsSuggestionRetrieve = async (
    projectId: string,
    jobId: string,
    options?: RequestInit
): Promise<AEOPromptSuggestionJobApi> => {
    return apiMutator<AEOPromptSuggestionJobApi>(getAeoPromptsSuggestionRetrieveUrl(projectId, jobId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsTopicBrandPromptsUrl = (projectId: string, params: AeoPromptsTopicBrandPromptsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/aeo_prompts/topic_brand_prompts/?${stringifiedParams}`
        : `/api/projects/${projectId}/aeo_prompts/topic_brand_prompts/`
}

/**
 * Lists the prompts of one topic from 'date_from' to 'date_to' (default the last 30 days) in the project's timezone, each with the share of its answers that named the project and the share that named one ranked brand, and the average mention order of each. It is the detail behind one cell of the rankings' 'topic_brands'. Pass the 'date_from', 'date_to', 'branded', 'engine', 'topic' and 'current_prompts' values of those rankings, so the same brands rank, with the cell's topic in 'brand_topic' and its brand in 'brand'.
 * @summary Compare the project with one brand across a topic's prompts
 */
export const aeoPromptsTopicBrandPrompts = async (
    projectId: string,
    params: AeoPromptsTopicBrandPromptsParams,
    options?: RequestInit
): Promise<AEOPromptSetTopicBrandPromptsApi> => {
    return apiMutator<AEOPromptSetTopicBrandPromptsApi>(getAeoPromptsTopicBrandPromptsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsTopicsUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/topics/`
}

/**
 * Lists the topics in the project's AEO prompt set, with the number of prompts in each. Archived prompts are not counted, and a topic only archived prompts have is left out.
 * @summary List AEO prompt topics
 */
export const aeoPromptsTopics = async (projectId: string, options?: RequestInit): Promise<AEOPromptTopicApi[]> => {
    return apiMutator<AEOPromptTopicApi[]>(getAeoPromptsTopicsUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoPromptsTopicsMergeUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/topics/merge/`
}

/**
 * Moves every prompt of one topic, archived prompts included, to another topic, along with the past checks that ran with it. The first topic is gone afterwards. Prompt versions don't change.
 * @summary Merge two AEO prompt topics
 */
export const aeoPromptsTopicsMerge = async (
    projectId: string,
    aEOPromptTopicMergeRequestApi: AEOPromptTopicMergeRequestApi,
    options?: RequestInit
): Promise<AEOPromptTopicChangeApi> => {
    return apiMutator<AEOPromptTopicChangeApi>(getAeoPromptsTopicsMergeUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptTopicMergeRequestApi),
    })
}

export const getAeoPromptsTopicsRemoveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/topics/remove/`
}

/**
 * Removes a topic from every prompt that has it, archived prompts included, and from the past checks that ran with it. The prompts are kept and have no topic afterwards. Prompt versions don't change.
 * @summary Remove an AEO prompt topic
 */
export const aeoPromptsTopicsRemove = async (
    projectId: string,
    aEOPromptTopicRemoveRequestApi: AEOPromptTopicRemoveRequestApi,
    options?: RequestInit
): Promise<AEOPromptTopicChangeApi> => {
    return apiMutator<AEOPromptTopicChangeApi>(getAeoPromptsTopicsRemoveUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptTopicRemoveRequestApi),
    })
}

export const getAeoPromptsTopicsRenameUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_prompts/topics/rename/`
}

/**
 * Renames a topic on every prompt that has it, archived prompts included, and on the past checks that ran with it, so the reports show its history under the new name. Prompt versions don't change.
 * @summary Rename an AEO prompt topic
 */
export const aeoPromptsTopicsRename = async (
    projectId: string,
    aEOPromptTopicRenameRequestApi: AEOPromptTopicRenameRequestApi,
    options?: RequestInit
): Promise<AEOPromptTopicChangeApi> => {
    return apiMutator<AEOPromptTopicChangeApi>(getAeoPromptsTopicsRenameUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOPromptTopicRenameRequestApi),
    })
}

export const getAeoSetupCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_setup/`
}

/**
 * Sets up AI visibility tracking for the project in one job. Requires AI data processing approved for the organization. In order, it adds the site as the project's own brand; has PostHog suggest 20 prompts and saves them, with the competitors the model found saved as suggested competitors for a person to confirm; queues the first citation check run when run_first_check is set; and has PostHog suggest 20 keywords and saves them. With run_first_check the prompts are saved active and the first run uses the enabled engines; each check is a paid call to every enabled engine, and each engine keeps checking active prompts on its schedule. Prompts that would pass the project's max_active_prompts are saved paused. Without run_first_check, new prompts are saved paused, so nothing is checked or spent until they are turned on. A step the project already covers is skipped: an own brand exists, 10 or more unarchived prompts, 10 or more keywords, or any check already recorded. With engines, the chosen engines are turned on and every other one off before the job starts. Returns a pending job right away; poll GET aeo_setup/<id>/ until it completes, which takes a few minutes. Running it again only fills the gaps.
 * @summary Set up AI visibility
 */
export const aeoSetupCreate = async (
    projectId: string,
    aEOSetupRequestApi?: AEOSetupRequestApi,
    options?: RequestInit
): Promise<AEOSetupJobApi> => {
    return apiMutator<AEOSetupJobApi>(getAeoSetupCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(aEOSetupRequestApi),
    })
}

export const getAeoSetupRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_setup/${id}/`
}

/**
 * Gets a setup job started with POST aeo_setup/, with the state of each step. Jobs expire an hour after their last update.
 * @summary Get AEO setup job
 */
export const aeoSetupRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<AEOSetupJobApi> => {
    return apiMutator<AEOSetupJobApi>(getAeoSetupRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getAeoSetupCancelUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/aeo_setup/${id}/cancel/`
}

/**
 * Cancels a pending setup job. It saves nothing more, and its first run is stopped, or skipped if it hasn't started. What the job already saved stays; POST aeo_setup/reset/ removes it. A finished job is returned unchanged.
 * @summary Cancel AEO setup
 */
export const aeoSetupCancel = async (projectId: string, id: string, options?: RequestInit): Promise<AEOSetupJobApi> => {
    return apiMutator<AEOSetupJobApi>(getAeoSetupCancelUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getAeoSetupContextUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_setup/context/`
}

/**
 * Gets what PostHog already knows about the project for AI visibility setup: the domains it may be about, from its own brands, authorized URLs, recording domains and pageview hosts, and how many prompts, keywords and checks it has. Use the first website as the default domain for POST aeo_setup/.
 * @summary Get AEO setup context
 */
export const aeoSetupContext = async (projectId: string, options?: RequestInit): Promise<AEOSetupContextApi> => {
    return apiMutator<AEOSetupContextApi>(getAeoSetupContextUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getAeoSetupResetUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_setup/reset/`
}

/**
 * Undoes what setup saved so the project can be set up again, such as for another site: archives the prompts that have answers, deletes the rest, removes every keyword, and turns the own site and the competitors suggested for it back into cited domains. Checks already collected, confirmed competitors and engine settings stay. Run POST aeo_setup/ afterwards to set up again.
 * @summary Reset AEO setup
 */
export const aeoSetupReset = async (projectId: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getAeoSetupResetUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getAeoSetupStopChecksUrl = (projectId: string) => {
    return `/api/projects/${projectId}/aeo_setup/stop_checks/`
}

/**
 * Stops the project's check run, such as the first run that setup queued. Checks already in flight finish and are kept; the rest are dropped, so they cost nothing. If setup has yet to queue its run, that run is skipped. Prompts and engines stay on, so the next scheduled run checks them as usual.
 * @summary Stop the AEO check run
 */
export const aeoSetupStopChecks = async (projectId: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getAeoSetupStopChecksUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getHeatmapCapturePagesRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/heatmap_capture/pages/`
}

export const heatmapCapturePagesRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<HeatmapCapturePagesApi> => {
    return apiMutator<HeatmapCapturePagesApi>(getHeatmapCapturePagesRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getHeatmapCaptureSettingsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/heatmap_capture/settings/`
}

export const heatmapCaptureSettingsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<HeatmapCaptureSettingsApi> => {
    return apiMutator<HeatmapCaptureSettingsApi>(getHeatmapCaptureSettingsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getHeatmapCaptureSettingsUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/heatmap_capture/settings/`
}

export const heatmapCaptureSettingsUpdate = async (
    projectId: string,
    patchedHeatmapCaptureSettingsRequestApi?: PatchedHeatmapCaptureSettingsRequestApi,
    options?: RequestInit
): Promise<HeatmapCaptureSettingsApi> => {
    return apiMutator<HeatmapCaptureSettingsApi>(getHeatmapCaptureSettingsUpdateUrl(projectId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedHeatmapCaptureSettingsRequestApi),
    })
}

export const getHeatmapScreenshotSettingsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/heatmap_screenshot/settings/`
}

export const heatmapScreenshotSettingsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<HeatmapScreenshotSettingsApi> => {
    return apiMutator<HeatmapScreenshotSettingsApi>(getHeatmapScreenshotSettingsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getHeatmapScreenshotSettingsUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/heatmap_screenshot/settings/`
}

export const heatmapScreenshotSettingsUpdate = async (
    projectId: string,
    patchedHeatmapScreenshotSettingsRequestApi?: PatchedHeatmapScreenshotSettingsRequestApi,
    options?: RequestInit
): Promise<HeatmapScreenshotSettingsApi> => {
    return apiMutator<HeatmapScreenshotSettingsApi>(getHeatmapScreenshotSettingsUpdateUrl(projectId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedHeatmapScreenshotSettingsRequestApi),
    })
}

export const getHeatmapScreenshotsContentRetrieveUrl = (
    projectId: string,
    id: string,
    params?: HeatmapScreenshotsContentRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/heatmap_screenshots/${id}/content/?${stringifiedParams}`
        : `/api/projects/${projectId}/heatmap_screenshots/${id}/content/`
}

/**
 * Fetch the rendered screenshot image (JPEG bytes) for a saved heatmap at a given viewport width. Returns 202 with the saved-heatmap metadata while the screenshot is still being generated.
 */
export const heatmapScreenshotsContentRetrieve = async (
    projectId: string,
    id: string,
    params?: HeatmapScreenshotsContentRetrieveParams,
    options?: RequestInit
): Promise<Blob | HeatmapScreenshotResponseApi> => {
    return apiMutator<Blob | HeatmapScreenshotResponseApi>(
        getHeatmapScreenshotsContentRetrieveUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getHeatmapsListUrl = (projectId: string, params?: HeatmapsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/heatmaps/?${stringifiedParams}`
        : `/api/projects/${projectId}/heatmaps/`
}

/**
 * Aggregated heatmap interactions for a page. For type 'click'/'rageclick'/'mousemove' each result is a point with relative x, absolute client-y, and a count. For type 'scrolldepth' the response is scroll-depth buckets instead (cumulative reach down the page).
 */
export const heatmapsList = async (
    projectId: string,
    params?: HeatmapsListParams,
    options?: RequestInit
): Promise<HeatmapsResponseApi[]> => {
    return apiMutator<HeatmapsResponseApi[]>(getHeatmapsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getHeatmapsEventsRetrieveUrl = (projectId: string, params: HeatmapsEventsRetrieveParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/heatmaps/events/?${stringifiedParams}`
        : `/api/projects/${projectId}/heatmaps/events/`
}

/**
 * Drill into the individual session interactions behind one or more heatmap coordinates. Pass the 'points' you want to inspect (from the heatmaps list response) to get the underlying per-session events, so you can jump to the session recordings that produced a hotspot.
 */
export const heatmapsEventsRetrieve = async (
    projectId: string,
    params: HeatmapsEventsRetrieveParams,
    options?: RequestInit
): Promise<HeatmapEventsResponseApi> => {
    return apiMutator<HeatmapEventsResponseApi>(getHeatmapsEventsRetrieveUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getSavedListUrl = (projectId: string, params?: SavedListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/saved/?${stringifiedParams}`
        : `/api/projects/${projectId}/saved/`
}

/**
 * List saved heatmaps for the project. A saved heatmap pins a page URL and a set of viewport widths, and (for type 'screenshot') renders the page so heatmap data can be overlaid on it.
 */
export const savedList = async (
    projectId: string,
    params?: SavedListParams,
    options?: RequestInit
): Promise<SavedHeatmapListResponseApi[]> => {
    return apiMutator<SavedHeatmapListResponseApi[]>(getSavedListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getSavedCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/saved/`
}

/**
 * Create a saved heatmap for a page URL. For type 'screenshot' (the default) this enqueues a headless render of the page at each target width; poll the saved heatmap or its content endpoint until status is 'completed'. Provide 'widths' to control which viewport widths are rendered.
 */
export const savedCreate = async (
    projectId: string,
    savedHeatmapRequestApi: SavedHeatmapRequestApi,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    return apiMutator<HeatmapScreenshotResponseApi>(getSavedCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(savedHeatmapRequestApi),
    })
}

export const getSavedRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/`
}

/**
 * Get a single saved heatmap by its short_id, including per-width render status.
 */
export const savedRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    return apiMutator<HeatmapScreenshotResponseApi>(getSavedRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getSavedPartialUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/`
}

/**
 * Update a saved heatmap (e.g. rename, change widths, or soft-delete via 'deleted'). Changing the URL of a 'screenshot' heatmap triggers a re-render.
 */
export const savedPartialUpdate = async (
    projectId: string,
    shortId: string,
    patchedSavedHeatmapRequestApi?: PatchedSavedHeatmapRequestApi,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    return apiMutator<HeatmapScreenshotResponseApi>(getSavedPartialUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedSavedHeatmapRequestApi),
    })
}

export const getSavedDestroyUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const savedDestroy = async (projectId: string, shortId: string, options?: RequestInit): Promise<unknown> => {
    return apiMutator<unknown>(getSavedDestroyUrl(projectId, shortId), {
        ...options,
        method: 'DELETE',
    })
}

export const getSavedRegenerateCreateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/regenerate/`
}

/**
 * Re-run screenshot generation for a saved heatmap of type 'screenshot'. Clears existing renders and re-renders at every target width; status returns to 'processing'.
 */
export const savedRegenerateCreate = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    return apiMutator<HeatmapScreenshotResponseApi>(getSavedRegenerateCreateUrl(projectId, shortId), {
        ...options,
        method: 'POST',
    })
}

export const getSavedScreenshotHistoryRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/screenshot_history/`
}

/**
 * List the daily screenshot captures kept for a saved heatmap, newest first. Each capture is a render of the page on that day at one viewport width, so the clicks of a day or a range can be viewed over the background that matches it. Captures older than the retention window are deleted.
 */
export const savedScreenshotHistoryRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<HeatmapScreenshotHistoryResponseApi> => {
    return apiMutator<HeatmapScreenshotHistoryResponseApi>(getSavedScreenshotHistoryRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getSavedScreenshotHistoryContentRetrieveUrl = (
    projectId: string,
    shortId: string,
    historyId: string,
    params: SavedScreenshotHistoryContentRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/saved/${shortId}/screenshot_history/${historyId}/content/?${stringifiedParams}`
        : `/api/projects/${projectId}/saved/${shortId}/screenshot_history/${historyId}/content/`
}

/**
 * Fetch the JPEG for one daily capture, or its thumbnail. The list endpoint hands out versioned URLs, so the response carries a private day-long cache lifetime and an ETag that changes when the day is captured again.
 */
export const savedScreenshotHistoryContentRetrieve = async (
    projectId: string,
    shortId: string,
    historyId: string,
    params: SavedScreenshotHistoryContentRetrieveParams,
    options?: RequestInit
): Promise<Blob> => {
    return apiMutator<Blob>(getSavedScreenshotHistoryContentRetrieveUrl(projectId, shortId, historyId, params), {
        ...options,
        method: 'GET',
    })
}

export const getSavedScreenshotHistoryCaptureCreateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/screenshot_history/capture/`
}

/**
 * Render and keep a capture of the page now, instead of waiting for the daily run, for example right after a deploy. The render runs in the background; poll the history list for the new capture. A capture requested on a day that already has one replaces that day's image.
 */
export const savedScreenshotHistoryCaptureCreate = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<HeatmapScreenshotHistoryCaptureResponseApi> => {
    return apiMutator<HeatmapScreenshotHistoryCaptureResponseApi>(
        getSavedScreenshotHistoryCaptureCreateUrl(projectId, shortId),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getSavedScreenshotHistoryRequestsRetrieveUrl = (projectId: string, shortId: string, requestId: string) => {
    return `/api/projects/${projectId}/saved/${shortId}/screenshot_history/requests/${requestId}/`
}

/**
 * Read the outcome of a capture request.
 */
export const savedScreenshotHistoryRequestsRetrieve = async (
    projectId: string,
    shortId: string,
    requestId: string,
    options?: RequestInit
): Promise<HeatmapCaptureRequestApi> => {
    return apiMutator<HeatmapCaptureRequestApi>(
        getSavedScreenshotHistoryRequestsRetrieveUrl(projectId, shortId, requestId),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getSavedCaptureCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/saved/capture/`
}

/**
 * Persist screenshots captured client-side by the on-page toolbar as a completed screenshot heatmap. No headless render is enqueued: the toolbar runs in the user's authenticated browser, so this is the path for pages behind a login that Browserless cannot reach. Send one 'image'+'width', or 'images'+'widths' parallel arrays to store several viewport widths on one heatmap (the toolbar re-lays out the page at each width and captures it, matching the widths the server renders). The image bytes are stored and served only through the authenticated content endpoint. The optional data URL selects which pages supply the overlay data and defaults to the captured URL.
 */
export const savedCaptureCreate = async (
    projectId: string,
    savedHeatmapCaptureRequestApi: SavedHeatmapCaptureRequestApi,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    const formData = new FormData()
    if (savedHeatmapCaptureRequestApi.image !== undefined && savedHeatmapCaptureRequestApi.image !== null) {
        formData.append(`image`, savedHeatmapCaptureRequestApi.image)
    }
    if (savedHeatmapCaptureRequestApi.width !== undefined) {
        formData.append(`width`, savedHeatmapCaptureRequestApi.width.toString())
    }
    if (savedHeatmapCaptureRequestApi.images !== undefined) {
        savedHeatmapCaptureRequestApi.images.forEach((value) => formData.append(`images`, value))
    }
    if (savedHeatmapCaptureRequestApi.widths !== undefined) {
        savedHeatmapCaptureRequestApi.widths.forEach((value) => formData.append(`widths`, value.toString()))
    }
    formData.append(`url`, savedHeatmapCaptureRequestApi.url)
    if (savedHeatmapCaptureRequestApi.data_url !== undefined) {
        formData.append(`data_url`, savedHeatmapCaptureRequestApi.data_url)
    }
    if (savedHeatmapCaptureRequestApi.name !== undefined) {
        formData.append(`name`, savedHeatmapCaptureRequestApi.name)
    }

    return apiMutator<HeatmapScreenshotResponseApi>(getSavedCaptureCreateUrl(projectId), {
        ...options,
        method: 'POST',
        body: formData,
    })
}

export const getSavedPreflightCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/saved/preflight/`
}

/**
 * Fetch a page URL server-side and report whether it allows being embedded in the live preview iframe, plus the HTTP status it returned. The live preview loads the customer's site directly in their browser, so a site that sends X-Frame-Options or a restrictive frame-ancestors will never render, and a 4xx or 5xx from the site's own host or CDN leaves an empty frame with no explanation. This endpoint makes both cases explainable. The fetch comes from PostHog's own network rather than from the screenshot renderer, so a host that varies its response by IP or user agent can answer this differently than it answers a screenshot render. Settled verdicts are cached briefly, so repeat checks for the same URL do not refetch it.
 * @summary Check whether a page can back a heatmap
 */
export const savedPreflightCreate = async (
    projectId: string,
    heatmapPreflightRequestApi: HeatmapPreflightRequestApi,
    options?: RequestInit
): Promise<HeatmapPreflightResponseApi> => {
    return apiMutator<HeatmapPreflightResponseApi>(getSavedPreflightCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(heatmapPreflightRequestApi),
    })
}

export const getSavedPrewarmCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/saved/prewarm/`
}

/**
 * Speculatively render a screenshot for a page URL ahead of heatmap creation, so it's ready (or closer to ready) by the time the user reaches the generation screen. Renders a single preview width. Idempotent within a short window: returns the existing in-flight or completed prewarm render for the same URL and consent setting if one exists (200), otherwise starts a new one (201). The result is reused when a heatmap is later created for the same URL.
 */
export const savedPrewarmCreate = async (
    projectId: string,
    heatmapPrewarmRequestApi: HeatmapPrewarmRequestApi,
    options?: RequestInit
): Promise<HeatmapScreenshotResponseApi> => {
    return apiMutator<HeatmapScreenshotResponseApi>(getSavedPrewarmCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(heatmapPrewarmRequestApi),
    })
}

export const getWebAnalyticsFetchLlmsTxtUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics/llms_txt/`
}

/**
 * Loads an llms.txt file from a public URL for coverage analysis without saving it.
 * @summary Load an llms.txt file
 */
export const webAnalyticsFetchLlmsTxt = async (
    projectId: string,
    llmsTxtFetchRequestApi: LlmsTxtFetchRequestApi,
    options?: RequestInit
): Promise<LlmsTxtFetchResponseApi> => {
    return apiMutator<LlmsTxtFetchResponseApi>(getWebAnalyticsFetchLlmsTxtUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(llmsTxtFetchRequestApi),
    })
}

export const getWebAnalyticsRecapUrl = (projectId: string, params?: WebAnalyticsRecapParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics/recap/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics/recap/`
}

/**
 * The 'Wrapped'-style weekly recap: everything in the weekly digest (visitors, pageviews, sessions, bounce rate, average session duration with period-over-period comparisons, top pages, top sources, and goals) plus a single derived weekly persona and a short list of screenshot-worthy highlights for the period.
 * @summary Weekly web analytics recap
 */
export const webAnalyticsRecap = async (
    projectId: string,
    params?: WebAnalyticsRecapParams,
    options?: RequestInit
): Promise<WebAnalyticsRecapResponseApi> => {
    return apiMutator<WebAnalyticsRecapResponseApi>(getWebAnalyticsRecapUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsWeeklyDigestUrl = (projectId: string, params?: WebAnalyticsWeeklyDigestParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics/weekly_digest/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics/weekly_digest/`
}

/**
 * Summarizes a project's web analytics over the last `days` complete days, ending yesterday (default 7): unique visitors, pageviews, sessions, bounce rate, and average session duration compared with the equal-length period before, plus the top 5 pages, top 5 traffic sources, and goal conversions. Test accounts are excluded when the project's default says so; see `metadata.filter_test_accounts`.
 * @summary Summarize web analytics
 */
export const webAnalyticsWeeklyDigest = async (
    projectId: string,
    params?: WebAnalyticsWeeklyDigestParams,
    options?: RequestInit
): Promise<WeeklyDigestResponseApi> => {
    return apiMutator<WeeklyDigestResponseApi>(getWebAnalyticsWeeklyDigestUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsAchievementsAcknowledgeCelebrationUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/acknowledge_celebration/`
}

/**
 * Clears a pending celebration for the given track and stage once the client has shown it, so it isn't celebrated again. Idempotent.
 * @summary Acknowledge an achievement celebration
 */
export const webAnalyticsAchievementsAcknowledgeCelebration = async (
    projectId: string,
    acknowledgeCelebrationRequestApi: AcknowledgeCelebrationRequestApi,
    options?: RequestInit
): Promise<AcknowledgeCelebrationResponseApi> => {
    return apiMutator<AcknowledgeCelebrationResponseApi>(
        getWebAnalyticsAchievementsAcknowledgeCelebrationUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(acknowledgeCelebrationRequestApi),
        }
    )
}

export const getWebAnalyticsAchievementsOverviewUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/overview/`
}

/**
 * Returns the achievement track definitions (thresholds resolved for the requesting user's streak-cadence arm), the user's progress, and any newly unlocked stages awaiting an in-session celebration.
 * @summary Get Web analytics achievements overview
 */
export const webAnalyticsAchievementsOverview = async (
    projectId: string,
    options?: RequestInit
): Promise<AchievementsListResponseApi> => {
    return apiMutator<AchievementsListResponseApi>(getWebAnalyticsAchievementsOverviewUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsAchievementsPreferencesUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/preferences/`
}

/**
 * Returns the requesting user's per-project Web analytics achievements preferences.
 * @summary Get Web analytics achievements preferences
 */
export const webAnalyticsAchievementsPreferences = async (
    projectId: string,
    options?: RequestInit
): Promise<WebAnalyticsUserPreferencesApi> => {
    return apiMutator<WebAnalyticsUserPreferencesApi>(getWebAnalyticsAchievementsPreferencesUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsAchievementsUpdatePreferencesUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/preferences/`
}

/**
 * Sets the requesting user's per-project Web analytics achievements preferences.
 * @summary Update Web analytics achievements preferences
 */
export const webAnalyticsAchievementsUpdatePreferences = async (
    projectId: string,
    webAnalyticsUserPreferencesApi: WebAnalyticsUserPreferencesApi,
    options?: RequestInit
): Promise<WebAnalyticsUserPreferencesApi> => {
    return apiMutator<WebAnalyticsUserPreferencesApi>(getWebAnalyticsAchievementsUpdatePreferencesUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(webAnalyticsUserPreferencesApi),
    })
}

export const getWebAnalyticsAchievementsRecordInteractionUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/record_interaction/`
}

/**
 * Idempotently increments the requesting user's first-party counter for an in-product Web analytics interaction (slicing data, or opening a session recording), which drives the Explorer and Detective achievement tracks.
 * @summary Record a Web analytics interaction
 */
export const webAnalyticsAchievementsRecordInteraction = async (
    projectId: string,
    recordInteractionRequestApi: RecordInteractionRequestApi,
    options?: RequestInit
): Promise<RecordInteractionResponseApi> => {
    return apiMutator<RecordInteractionResponseApi>(getWebAnalyticsAchievementsRecordInteractionUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(recordInteractionRequestApi),
    })
}

export const getWebAnalyticsAchievementsRecordVisitUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_achievements/record_visit/`
}

/**
 * Idempotently records that the requesting user opened Web analytics today (team-local date) and, unless recompute_achievements is false, refreshes the user's per-user achievement tracks. Intended to be called once per session.
 * @summary Record a Web analytics visit
 */
export const webAnalyticsAchievementsRecordVisit = async (
    projectId: string,
    recordVisitRequestApi?: RecordVisitRequestApi,
    options?: RequestInit
): Promise<RecordVisitResponseApi> => {
    return apiMutator<RecordVisitResponseApi>(getWebAnalyticsAchievementsRecordVisitUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(recordVisitRequestApi),
    })
}

export const getWebAnalyticsBotRulesListUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_bot_rules/`
}

/**
 * The project's own bot rules, in the order they are checked at query time.
 * @summary List custom bot rules
 */
export const webAnalyticsBotRulesList = async (
    projectId: string,
    options?: RequestInit
): Promise<WebAnalyticsBotRuleApi[]> => {
    return apiMutator<WebAnalyticsBotRuleApi[]>(getWebAnalyticsBotRulesListUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsBotRulesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_bot_rules/`
}

/**
 * Add one bot rule to the project. A rule combines one or more single-property conditions with AND or OR. A pattern is rejected if it cannot run, because a broken rule would break every query that classifies traffic for the project.
 * @summary Create a custom bot rule
 */
export const webAnalyticsBotRulesCreate = async (
    projectId: string,
    webAnalyticsBotRuleApi: NonReadonly<WebAnalyticsBotRuleApi>,
    options?: RequestInit
): Promise<WebAnalyticsBotRuleApi> => {
    return apiMutator<WebAnalyticsBotRuleApi>(getWebAnalyticsBotRulesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(webAnalyticsBotRuleApi),
    })
}

export const getWebAnalyticsBotRulesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_bot_rules/${id}/`
}

/**
 * Remove one bot rule by its id. The built-in bot list is unaffected.
 * @summary Delete a custom bot rule
 */
export const webAnalyticsBotRulesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getWebAnalyticsBotRulesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getWebAnalyticsContentAutopilotOpportunitiesListUrl = (
    projectId: string,
    params: WebAnalyticsContentAutopilotOpportunitiesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/`
}

export const webAnalyticsContentAutopilotOpportunitiesList = async (
    projectId: string,
    params: WebAnalyticsContentAutopilotOpportunitiesListParams,
    options?: RequestInit
): Promise<PaginatedContentAutopilotOpportunityListApi> => {
    return apiMutator<PaginatedContentAutopilotOpportunityListApi>(
        getWebAnalyticsContentAutopilotOpportunitiesListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotOpportunitiesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/${id}/`
}

export const webAnalyticsContentAutopilotOpportunitiesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotOpportunityApi> => {
    return apiMutator<ContentAutopilotOpportunityApi>(
        getWebAnalyticsContentAutopilotOpportunitiesRetrieveUrl(projectId, id),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotOpportunitiesDismissUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/${id}/dismiss/`
}

/**
 * Marks an opportunity as dismissed. It stays dismissed across refreshes, and list responses still include it with status `dismissed`.
 * @summary Dismiss a content opportunity
 */
export const webAnalyticsContentAutopilotOpportunitiesDismiss = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotOpportunityApi> => {
    return apiMutator<ContentAutopilotOpportunityApi>(
        getWebAnalyticsContentAutopilotOpportunitiesDismissUrl(projectId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getWebAnalyticsContentAutopilotOpportunitiesDraftUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/draft/`
}

/**
 * Starts a run that researches and drafts content for the selected opportunities.
 * @summary Draft content for opportunities
 */
export const webAnalyticsContentAutopilotOpportunitiesDraft = async (
    projectId: string,
    contentAutopilotOpportunityDraftRequestApi: ContentAutopilotOpportunityDraftRequestApi,
    options?: RequestInit
): Promise<ContentAutopilotRunApi> => {
    return apiMutator<ContentAutopilotRunApi>(getWebAnalyticsContentAutopilotOpportunitiesDraftUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(contentAutopilotOpportunityDraftRequestApi),
    })
}

export const getWebAnalyticsContentAutopilotOpportunitiesRefreshUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_opportunities/refresh/`
}

/**
 * Re-reads AI citation checks and updates the site's content opportunities. Makes no model calls.
 * @summary Refresh content opportunities
 */
export const webAnalyticsContentAutopilotOpportunitiesRefresh = async (
    projectId: string,
    contentAutopilotOpportunityRefreshRequestApi: ContentAutopilotOpportunityRefreshRequestApi,
    options?: RequestInit
): Promise<ContentAutopilotOpportunityApi[]> => {
    return apiMutator<ContentAutopilotOpportunityApi[]>(
        getWebAnalyticsContentAutopilotOpportunitiesRefreshUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(contentAutopilotOpportunityRefreshRequestApi),
        }
    )
}

export const getWebAnalyticsContentAutopilotProfilesListUrl = (
    projectId: string,
    params?: WebAnalyticsContentAutopilotProfilesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/`
}

export const webAnalyticsContentAutopilotProfilesList = async (
    projectId: string,
    params?: WebAnalyticsContentAutopilotProfilesListParams,
    options?: RequestInit
): Promise<PaginatedContentAutopilotSiteProfileListApi> => {
    return apiMutator<PaginatedContentAutopilotSiteProfileListApi>(
        getWebAnalyticsContentAutopilotProfilesListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotProfilesCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/`
}

export const webAnalyticsContentAutopilotProfilesCreate = async (
    projectId: string,
    contentAutopilotSiteProfileApi: NonReadonly<ContentAutopilotSiteProfileApi>,
    options?: RequestInit
): Promise<ContentAutopilotSiteProfileApi> => {
    return apiMutator<ContentAutopilotSiteProfileApi>(getWebAnalyticsContentAutopilotProfilesCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(contentAutopilotSiteProfileApi),
    })
}

export const getWebAnalyticsContentAutopilotProfilesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/${id}/`
}

export const webAnalyticsContentAutopilotProfilesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotSiteProfileApi> => {
    return apiMutator<ContentAutopilotSiteProfileApi>(
        getWebAnalyticsContentAutopilotProfilesRetrieveUrl(projectId, id),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotProfilesPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/${id}/`
}

export const webAnalyticsContentAutopilotProfilesPartialUpdate = async (
    projectId: string,
    id: string,
    patchedContentAutopilotSiteProfileApi?: NonReadonly<PatchedContentAutopilotSiteProfileApi>,
    options?: RequestInit
): Promise<ContentAutopilotSiteProfileApi> => {
    return apiMutator<ContentAutopilotSiteProfileApi>(
        getWebAnalyticsContentAutopilotProfilesPartialUpdateUrl(projectId, id),
        {
            ...options,
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(patchedContentAutopilotSiteProfileApi),
        }
    )
}

export const getWebAnalyticsContentAutopilotProfilesDestroyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/${id}/`
}

export const webAnalyticsContentAutopilotProfilesDestroy = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getWebAnalyticsContentAutopilotProfilesDestroyUrl(projectId, id), {
        ...options,
        method: 'DELETE',
    })
}

export const getWebAnalyticsContentAutopilotProfilesDiscoverUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_profiles/discover/`
}

/**
 * Inspects a public site for its canonical origin, name, and sitemap URLs.
 * @summary Discover content autopilot site settings
 */
export const webAnalyticsContentAutopilotProfilesDiscover = async (
    projectId: string,
    contentAutopilotSiteDiscoveryRequestApi: ContentAutopilotSiteDiscoveryRequestApi,
    options?: RequestInit
): Promise<ContentAutopilotSiteDiscoveryResponseApi> => {
    return apiMutator<ContentAutopilotSiteDiscoveryResponseApi>(
        getWebAnalyticsContentAutopilotProfilesDiscoverUrl(projectId),
        {
            ...options,
            method: 'POST',
            headers: { 'Content-Type': 'application/json', ...options?.headers },
            body: JSON.stringify(contentAutopilotSiteDiscoveryRequestApi),
        }
    )
}

export const getWebAnalyticsContentAutopilotProposalsListUrl = (
    projectId: string,
    params?: WebAnalyticsContentAutopilotProposalsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/`
}

export const webAnalyticsContentAutopilotProposalsList = async (
    projectId: string,
    params?: WebAnalyticsContentAutopilotProposalsListParams,
    options?: RequestInit
): Promise<PaginatedContentAutopilotProposalListListApi> => {
    return apiMutator<PaginatedContentAutopilotProposalListListApi>(
        getWebAnalyticsContentAutopilotProposalsListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotProposalsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/${id}/`
}

export const webAnalyticsContentAutopilotProposalsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotProposalApi> => {
    return apiMutator<ContentAutopilotProposalApi>(getWebAnalyticsContentAutopilotProposalsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsContentAutopilotProposalsEditUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/${id}/edit/`
}

/**
 * Saves reviewed Markdown and its structured package without publishing it.
 * @summary Edit a content proposal
 */
export const webAnalyticsContentAutopilotProposalsEdit = async (
    projectId: string,
    id: string,
    contentAutopilotProposalEditRequestApi: ContentAutopilotProposalEditRequestApi,
    options?: RequestInit
): Promise<ContentAutopilotProposalApi> => {
    return apiMutator<ContentAutopilotProposalApi>(getWebAnalyticsContentAutopilotProposalsEditUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(contentAutopilotProposalEditRequestApi),
    })
}

export const getWebAnalyticsContentAutopilotProposalsExportUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/${id}/export/`
}

/**
 * Returns validated Markdown and structured JSON without publishing it.
 * @summary Export a content proposal
 */
export const webAnalyticsContentAutopilotProposalsExport = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotExportResponseApi> => {
    return apiMutator<ContentAutopilotExportResponseApi>(
        getWebAnalyticsContentAutopilotProposalsExportUrl(projectId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getWebAnalyticsContentAutopilotProposalsRegenerateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/${id}/regenerate/`
}

/**
 * Returns a proposal to generation while keeping its previous result inspectable in history.
 * @summary Regenerate a content proposal
 */
export const webAnalyticsContentAutopilotProposalsRegenerate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotProposalApi> => {
    return apiMutator<ContentAutopilotProposalApi>(
        getWebAnalyticsContentAutopilotProposalsRegenerateUrl(projectId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getWebAnalyticsContentAutopilotProposalsRejectUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_proposals/${id}/reject/`
}

/**
 * Rejects a proposal without changing the public site.
 * @summary Reject a content proposal
 */
export const webAnalyticsContentAutopilotProposalsReject = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotProposalApi> => {
    return apiMutator<ContentAutopilotProposalApi>(getWebAnalyticsContentAutopilotProposalsRejectUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getWebAnalyticsContentAutopilotRunsListUrl = (
    projectId: string,
    params?: WebAnalyticsContentAutopilotRunsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics_content_autopilot_runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics_content_autopilot_runs/`
}

export const webAnalyticsContentAutopilotRunsList = async (
    projectId: string,
    params?: WebAnalyticsContentAutopilotRunsListParams,
    options?: RequestInit
): Promise<PaginatedContentAutopilotRunListApi> => {
    return apiMutator<PaginatedContentAutopilotRunListApi>(
        getWebAnalyticsContentAutopilotRunsListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsContentAutopilotRunsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_runs/${id}/`
}

export const webAnalyticsContentAutopilotRunsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotRunApi> => {
    return apiMutator<ContentAutopilotRunApi>(getWebAnalyticsContentAutopilotRunsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsContentAutopilotRunsCancelUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_runs/${id}/cancel/`
}

/**
 * Stops a pending or generating run without creating content writes.
 * @summary Cancel a content autopilot run
 */
export const webAnalyticsContentAutopilotRunsCancel = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ContentAutopilotRunApi> => {
    return apiMutator<ContentAutopilotRunApi>(getWebAnalyticsContentAutopilotRunsCancelUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getWebAnalyticsContentAutopilotRunsStartUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_content_autopilot_runs/start/`
}

/**
 * Captures the current profile and creates one pending on-demand content research run.
 * @summary Start a content autopilot run
 */
export const webAnalyticsContentAutopilotRunsStart = async (
    projectId: string,
    contentAutopilotRunStartRequestApi: ContentAutopilotRunStartRequestApi,
    options?: RequestInit
): Promise<ContentAutopilotRunApi> => {
    return apiMutator<ContentAutopilotRunApi>(getWebAnalyticsContentAutopilotRunsStartUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(contentAutopilotRunStartRequestApi),
    })
}

export const getWebAnalyticsFilterPresetsListUrl = (
    projectId: string,
    params?: WebAnalyticsFilterPresetsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/web_analytics_filter_presets/?${stringifiedParams}`
        : `/api/projects/${projectId}/web_analytics_filter_presets/`
}

export const webAnalyticsFilterPresetsList = async (
    projectId: string,
    params?: WebAnalyticsFilterPresetsListParams,
    options?: RequestInit
): Promise<PaginatedWebAnalyticsFilterPresetListApi> => {
    return apiMutator<PaginatedWebAnalyticsFilterPresetListApi>(
        getWebAnalyticsFilterPresetsListUrl(projectId, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsFilterPresetsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_filter_presets/`
}

export const webAnalyticsFilterPresetsCreate = async (
    projectId: string,
    webAnalyticsFilterPresetApi: NonReadonly<WebAnalyticsFilterPresetApi>,
    options?: RequestInit
): Promise<WebAnalyticsFilterPresetApi> => {
    return apiMutator<WebAnalyticsFilterPresetApi>(getWebAnalyticsFilterPresetsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(webAnalyticsFilterPresetApi),
    })
}

export const getWebAnalyticsFilterPresetsRetrieveUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/web_analytics_filter_presets/${shortId}/`
}

export const webAnalyticsFilterPresetsRetrieve = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<WebAnalyticsFilterPresetApi> => {
    return apiMutator<WebAnalyticsFilterPresetApi>(getWebAnalyticsFilterPresetsRetrieveUrl(projectId, shortId), {
        ...options,
        method: 'GET',
    })
}

export const getWebAnalyticsFilterPresetsUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/web_analytics_filter_presets/${shortId}/`
}

export const webAnalyticsFilterPresetsUpdate = async (
    projectId: string,
    shortId: string,
    webAnalyticsFilterPresetApi: NonReadonly<WebAnalyticsFilterPresetApi>,
    options?: RequestInit
): Promise<WebAnalyticsFilterPresetApi> => {
    return apiMutator<WebAnalyticsFilterPresetApi>(getWebAnalyticsFilterPresetsUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(webAnalyticsFilterPresetApi),
    })
}

export const getWebAnalyticsFilterPresetsPartialUpdateUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/web_analytics_filter_presets/${shortId}/`
}

export const webAnalyticsFilterPresetsPartialUpdate = async (
    projectId: string,
    shortId: string,
    patchedWebAnalyticsFilterPresetApi?: NonReadonly<PatchedWebAnalyticsFilterPresetApi>,
    options?: RequestInit
): Promise<WebAnalyticsFilterPresetApi> => {
    return apiMutator<WebAnalyticsFilterPresetApi>(getWebAnalyticsFilterPresetsPartialUpdateUrl(projectId, shortId), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedWebAnalyticsFilterPresetApi),
    })
}

export const getWebAnalyticsFilterPresetsDestroyUrl = (projectId: string, shortId: string) => {
    return `/api/projects/${projectId}/web_analytics_filter_presets/${shortId}/`
}

/**
 * Hard delete of this model is not allowed. Use a patch API call to set "deleted" to true
 */
export const webAnalyticsFilterPresetsDestroy = async (
    projectId: string,
    shortId: string,
    options?: RequestInit
): Promise<unknown> => {
    return apiMutator<unknown>(getWebAnalyticsFilterPresetsDestroyUrl(projectId, shortId), {
        ...options,
        method: 'DELETE',
    })
}

export const getWebAnalyticsPathCleaningSuggestionsApplyUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_path_cleaning_suggestions/${id}/apply/`
}

/**
 * Merges the suggestion's rules into the team's path_cleaning_filters (never overwrites existing rules) and resolves the underlying health issue. Requires project admin, matching the team API's gate on path_cleaning_filters.
 * @summary Apply a path-cleaning suggestion
 */
export const webAnalyticsPathCleaningSuggestionsApply = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<ApplyPathCleaningSuggestionResponseApi> => {
    return apiMutator<ApplyPathCleaningSuggestionResponseApi>(
        getWebAnalyticsPathCleaningSuggestionsApplyUrl(projectId, id),
        {
            ...options,
            method: 'POST',
        }
    )
}

export const getWebAnalyticsPathCleaningSuggestionsPreviewUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/web_analytics_path_cleaning_suggestions/${id}/preview/`
}

/**
 * Applies the suggestion's rules (in order) to a fresh sample of the team's top paths and returns before/after pairs for the paths that would change. Computed on demand; path samples are never stored. Nothing is modified.
 * @summary Preview a path-cleaning suggestion on real paths
 */
export const webAnalyticsPathCleaningSuggestionsPreview = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<PreviewPathCleaningSuggestionResponseApi> => {
    return apiMutator<PreviewPathCleaningSuggestionResponseApi>(
        getWebAnalyticsPathCleaningSuggestionsPreviewUrl(projectId, id),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getWebAnalyticsPathCleaningSuggestionsGenerateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/web_analytics_path_cleaning_suggestions/generate/`
}

/**
 * Samples the team's recent paths, asks the LLM for cleaning rules, validates them against the real paths, and stores the result as a `path_cleaning_suggestions` health issue (replacing any previous active one). Runs even if the team already has rules. Returns the suggestion (or a skip status when there aren't enough paths to suggest from).
 * @summary Generate path-cleaning suggestions on demand
 */
export const webAnalyticsPathCleaningSuggestionsGenerate = async (
    projectId: string,
    options?: RequestInit
): Promise<GeneratePathCleaningSuggestionResponseApi> => {
    return apiMutator<GeneratePathCleaningSuggestionResponseApi>(
        getWebAnalyticsPathCleaningSuggestionsGenerateUrl(projectId),
        {
            ...options,
            method: 'POST',
        }
    )
}
