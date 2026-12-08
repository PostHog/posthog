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
    AttentionPullRequestListApi,
    AuthorFrictionDetailApi,
    AuthorFrictionListApi,
    AuthorLLMSpendListApi,
    BranchPRMatchApi,
    BrokenTestsResultApi,
    CICardSummaryApi,
    CIDataFreshnessApi,
    CIFailureLogsApi,
    CISignalsConfigApi,
    CISignalsConfigUpdateApi,
    CITimingContextApi,
    CurrentBranchHealthApi,
    DeliveryComparisonApi,
    DeliverySummaryApi,
    DepotCIRepoUsageApi,
    DoraOverviewApi,
    EngineeringAnalyticsAttentionPullRequestsParams,
    EngineeringAnalyticsAuthorFrictionDetailParams,
    EngineeringAnalyticsAuthorFrictionParams,
    EngineeringAnalyticsAuthorLlmSpendParams,
    EngineeringAnalyticsAuthorWorkflowCostsParams,
    EngineeringAnalyticsBrokenTestsParams,
    EngineeringAnalyticsCiCardsParams,
    EngineeringAnalyticsCiDataFreshnessParams,
    EngineeringAnalyticsCiFailureLogsParams,
    EngineeringAnalyticsCiTimingContextParams,
    EngineeringAnalyticsCurrentBranchHealthParams,
    EngineeringAnalyticsDeliveryComparisonParams,
    EngineeringAnalyticsDeliverySummaryParams,
    EngineeringAnalyticsDepotCiUsageParams,
    EngineeringAnalyticsDoraParams,
    EngineeringAnalyticsFlakyTestsParams,
    EngineeringAnalyticsJobAggregatesParams,
    EngineeringAnalyticsJobLogInsightsParams,
    EngineeringAnalyticsLlmSpendCoverageParams,
    EngineeringAnalyticsMasterFailuresParams,
    EngineeringAnalyticsPrCostParams,
    EngineeringAnalyticsPrLifecycleParams,
    EngineeringAnalyticsPrRunsParams,
    EngineeringAnalyticsPullRequestFrictionParams,
    EngineeringAnalyticsPullRequestTimelinesParams,
    EngineeringAnalyticsPullRequestsParams,
    EngineeringAnalyticsQuarantineParams,
    EngineeringAnalyticsRepoOverviewParams,
    EngineeringAnalyticsRepoRunActivityParams,
    EngineeringAnalyticsResolveBranchParams,
    EngineeringAnalyticsRevertOutcomesParams,
    EngineeringAnalyticsRunFailureLogsParams,
    EngineeringAnalyticsTeamCiActivityParams,
    EngineeringAnalyticsTeamCiHealthParams,
    EngineeringAnalyticsTeamMergeTrendParams,
    EngineeringAnalyticsTrunkQuarantineParams,
    EngineeringAnalyticsWorkflowHealthParams,
    EngineeringAnalyticsWorkflowJobsParams,
    EngineeringAnalyticsWorkflowRunActivityParams,
    EngineeringAnalyticsWorkflowRunParams,
    EngineeringAnalyticsWorkflowRunnerCostsParams,
    EngineeringAnalyticsWorkflowRunsParams,
    FlakyTestListApi,
    GitHubSourceApi,
    JobLogInsightsApi,
    LLMSpendCoverageApi,
    MasterFailureGroupApi,
    PRCostSummaryApi,
    PRLifecycleApi,
    PullRequestFrictionDetailApi,
    PullRequestListApi,
    PullRequestTimelinesApi,
    QuarantineFileApi,
    QuarantineRequestApi,
    QuarantineRequestResultApi,
    RepoOverviewApi,
    RevertOutcomesApi,
    RunFailureLogsApi,
    TeamCIActivityApi,
    TeamCIHealthListApi,
    TeamMergeTrendApi,
    TrunkQuarantineDebtApi,
    WorkflowCostApi,
    WorkflowHealthItemApi,
    WorkflowJobAggregateApi,
    WorkflowJobApi,
    WorkflowRunActivityApi,
    WorkflowRunDetailApi,
    WorkflowRunnerCostApi,
} from './api.schemas'

export const getEngineeringAnalyticsAttentionPullRequestsUrl = (
    projectId: string,
    params?: EngineeringAnalyticsAttentionPullRequestsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/attention_pull_requests/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/attention_pull_requests/`
}

/**
 * Open pull requests that need attention: failing CI, or stuck (open, non-draft, non-bot, older than 7 days), by the same rules as the ci_cards counts. Failing first, then newest, capped; `total` counts every match in the whole open backlog, however old. Cost and billable minutes can lag new CI by up to 5 minutes.
 */
export const engineeringAnalyticsAttentionPullRequests = async (
    projectId: string,
    params?: EngineeringAnalyticsAttentionPullRequestsParams,
    options?: RequestInit
): Promise<AttentionPullRequestListApi> => {
    return apiMutator<AttentionPullRequestListApi>(getEngineeringAnalyticsAttentionPullRequestsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsAuthorFrictionUrl = (
    projectId: string,
    params?: EngineeringAnalyticsAuthorFrictionParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/author_friction/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/author_friction/`
}

/**
 * Every author's friction over pull requests merged in the last 30 days, most first: red CI they did not cause, re-runs that failed again, CI waits, the wait for the first approval, merge-queue time and failed queue attempts, and rework. The score is a multiple of the typical author and never counts how much or how fast someone ships. Bots are excluded, and authors need at least 3 merged pull requests.
 */
export const engineeringAnalyticsAuthorFriction = async (
    projectId: string,
    params?: EngineeringAnalyticsAuthorFrictionParams,
    options?: RequestInit
): Promise<AuthorFrictionListApi> => {
    return apiMutator<AuthorFrictionListApi>(getEngineeringAnalyticsAuthorFrictionUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsAuthorFrictionDetailUrl = (
    projectId: string,
    params: EngineeringAnalyticsAuthorFrictionDetailParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/author_friction_detail/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/author_friction_detail/`
}

/**
 * One author's friction over pull requests merged in the last 30 days, next to the median of each of the author's teams, and the author's pull requests that added the most friction. Bots are excluded.
 */
export const engineeringAnalyticsAuthorFrictionDetail = async (
    projectId: string,
    params: EngineeringAnalyticsAuthorFrictionDetailParams,
    options?: RequestInit
): Promise<AuthorFrictionDetailApi> => {
    return apiMutator<AuthorFrictionDetailApi>(getEngineeringAnalyticsAuthorFrictionDetailUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsAuthorLlmSpendUrl = (
    projectId: string,
    params: EngineeringAnalyticsAuthorLlmSpendParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/author_llm_spend/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/author_llm_spend/`
}

/**
 * One author's pull requests active in a window (date_from default -30d), newest first, each with the agent LLM token spend attributed to it by git branch and AI session, the same rule as `pr_cost`.
 */
export const engineeringAnalyticsAuthorLlmSpend = async (
    projectId: string,
    params: EngineeringAnalyticsAuthorLlmSpendParams,
    options?: RequestInit
): Promise<AuthorLLMSpendListApi> => {
    return apiMutator<AuthorLLMSpendListApi>(getEngineeringAnalyticsAuthorLlmSpendUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsAuthorWorkflowCostsUrl = (
    projectId: string,
    params: EngineeringAnalyticsAuthorWorkflowCostsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/author_workflow_costs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/author_workflow_costs/`
}

/**
 * One author's estimated CI cost split by workflow over a window (date_from default -30d), highest spend first. Runs are attributed to the author through their pull requests (attribution is by PR number). Returns an empty list when the job-level source isn't synced.
 */
export const engineeringAnalyticsAuthorWorkflowCosts = async (
    projectId: string,
    params: EngineeringAnalyticsAuthorWorkflowCostsParams,
    options?: RequestInit
): Promise<WorkflowCostApi[]> => {
    return apiMutator<WorkflowCostApi[]>(getEngineeringAnalyticsAuthorWorkflowCostsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsBrokenTestsUrl = (
    projectId: string,
    params?: EngineeringAnalyticsBrokenTestsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/broken_tests/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/broken_tests/`
}

/**
 * The broken-tests triage panel: live CI failures over the last 2 days grouped into distinct failures (by test id + normalized error signature) and classified by how each is behaving right now: breaking trunk, blocking the merge queue, a new failure spreading across branches, probably-resolved, flaky, or one PR's own problem: ranked with the most urgent first. A blocking_merge_queue row is a failure on a merge-queue gate branch that never hit trunk: the commit had already passed the PR's own CI, so it is the semantic conflict the queue exists to catch, and it is holding up landings. Also returns breaking_master_jobs, the default-branch jobs whose latest run is red. Reach for this to answer 'what CI failures should I care about right now'; expand a row's latest_run_id via run_failure_logs for the failing lines. Fingerprinting is pytest-only for now (jest/playwright/cargo failures aren't grouped yet), and the breaking/resolved distinction needs the job-level source synced: without it those failures fall through to flaky/pr_only rather than being misreported.
 */
export const engineeringAnalyticsBrokenTests = async (
    projectId: string,
    params?: EngineeringAnalyticsBrokenTestsParams,
    options?: RequestInit
): Promise<BrokenTestsResultApi> => {
    return apiMutator<BrokenTestsResultApi>(getEngineeringAnalyticsBrokenTestsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCiSignalsConfigRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/engineering_analytics/ci-signals-config/`
}

/**
 * Return the atomic CI Signals configuration and aggregate GitHub warehouse sync status.
 */
export const engineeringAnalyticsCiSignalsConfigRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<CISignalsConfigApi> => {
    return apiMutator<CISignalsConfigApi>(getEngineeringAnalyticsCiSignalsConfigRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCiSignalsConfigUpdateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/engineering_analytics/ci-signals-config/`
}

/**
 * Enable or disable all CI signal detectors in one transaction.
 */
export const engineeringAnalyticsCiSignalsConfigUpdate = async (
    projectId: string,
    cISignalsConfigUpdateApi: CISignalsConfigUpdateApi,
    options?: RequestInit
): Promise<CISignalsConfigApi> => {
    return apiMutator<CISignalsConfigApi>(getEngineeringAnalyticsCiSignalsConfigUpdateUrl(projectId), {
        ...options,
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(cISignalsConfigUpdateApi),
    })
}

export const getEngineeringAnalyticsCiCardsUrl = (projectId: string, params?: EngineeringAnalyticsCiCardsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/ci_cards/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/ci_cards/`
}

/**
 * Headline counts for the open-PR backlog: open PRs, distinct repos, stuck PRs (open, non-draft, non-bot, older than 7 days), and PRs with failing CI. The failing-CI count rests on the head-SHA join and can lag until late CI completions settle.
 */
export const engineeringAnalyticsCiCards = async (
    projectId: string,
    params?: EngineeringAnalyticsCiCardsParams,
    options?: RequestInit
): Promise<CICardSummaryApi> => {
    return apiMutator<CICardSummaryApi>(getEngineeringAnalyticsCiCardsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCiDataFreshnessUrl = (
    projectId: string,
    params: EngineeringAnalyticsCiDataFreshnessParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/ci_data_freshness/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/ci_data_freshness/`
}

/**
 * When the stored CI data of a repository was last synced from its source: one time for workflow runs and one for workflow jobs. Every stored row is at least that fresh, so use these times, not the time of the request, to say how current a CI answer is. Each time is when the last completed sync started. For a repository that also syncs Depot CI, it is the older of the GitHub and the Depot CI time.
 */
export const engineeringAnalyticsCiDataFreshness = async (
    projectId: string,
    params: EngineeringAnalyticsCiDataFreshnessParams,
    options?: RequestInit
): Promise<CIDataFreshnessApi> => {
    return apiMutator<CIDataFreshnessApi>(getEngineeringAnalyticsCiDataFreshnessUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCiFailureLogsUrl = (
    projectId: string,
    params: EngineeringAnalyticsCiFailureLogsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/ci_failure_logs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/ci_failure_logs/`
}

/**
 * The thinned CI failure logs for a pull request, grouped by failed job. Resolves the PR to its workflow runs via the pull_requests association (all of the PR's pushes, not just the latest commit), then reads the Logs product joined on run_id. Returns failed jobs only (the worker fetches logs for failures); logs_available is false when CI hasn't failed, the logs aged out of the short Logs retention, or a fork PR has no run association. Each line carries its original 1-based line number in the full pre-thinning log; lines are the failure region (errors plus surrounding context, with omission markers), capped per job and overall.
 */
export const engineeringAnalyticsCiFailureLogs = async (
    projectId: string,
    params: EngineeringAnalyticsCiFailureLogsParams,
    options?: RequestInit
): Promise<CIFailureLogsApi> => {
    return apiMutator<CIFailureLogsApi>(getEngineeringAnalyticsCiFailureLogsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCiTimingContextUrl = (
    projectId: string,
    params: EngineeringAnalyticsCiTimingContextParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/ci_timing_context/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/ci_timing_context/`
}

/**
 * How long a selected workflow, matrix, job or step usually takes: compares it with runs of the same workflow on the repository's default branch over the last 7 days, from stored data only. A run counts only when it ran the same jobs on the same runner tiers, so the answer never mixes in a different workflow, job or runner. Pull request runs and merge queue runs are left out. At most the newest 40 default-branch runs are checked, and `sampled` is true when more existed. `average_seconds` and `sample_count` cover successful samples only, and `recent` lists the newest three matches of any status. `average_seconds` is null when no comparable run exists. `unavailable_reason` says why no comparison was made. Answers are cached for 5 minutes.
 */
export const engineeringAnalyticsCiTimingContext = async (
    projectId: string,
    params: EngineeringAnalyticsCiTimingContextParams,
    options?: RequestInit
): Promise<CITimingContextApi> => {
    return apiMutator<CITimingContextApi>(getEngineeringAnalyticsCiTimingContextUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsCurrentBranchHealthUrl = (
    projectId: string,
    params?: EngineeringAnalyticsCurrentBranchHealthParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/current_branch_health/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/current_branch_health/`
}

/**
 * Current default-branch CI verdict over the fixed last-24-hours window. Counts every workflow whose latest completed run failed or timed out; failing workflow names are a bounded preview. The default branch is detected from the same window, independently of analytics date filters.
 */
export const engineeringAnalyticsCurrentBranchHealth = async (
    projectId: string,
    params?: EngineeringAnalyticsCurrentBranchHealthParams,
    options?: RequestInit
): Promise<CurrentBranchHealthApi> => {
    return apiMutator<CurrentBranchHealthApi>(getEngineeringAnalyticsCurrentBranchHealthUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsDeliveryComparisonUrl = (
    projectId: string,
    params: EngineeringAnalyticsDeliveryComparisonParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/delivery_comparison/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/delivery_comparison/`
}

/**
 * One author's median ready to merged time, split at the first approval, next to the same medians for the author's own team and for the whole repository, over pull requests merged in the window (date_from default -30d). The team is picked from the author's GitHub teams that own code: a team that pr_number asked to review, else the team the author's pull requests asked to review most often, else every team. Bots and drafts are excluded.
 */
export const engineeringAnalyticsDeliveryComparison = async (
    projectId: string,
    params: EngineeringAnalyticsDeliveryComparisonParams,
    options?: RequestInit
): Promise<DeliveryComparisonApi> => {
    return apiMutator<DeliveryComparisonApi>(getEngineeringAnalyticsDeliveryComparisonUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsDeliverySummaryUrl = (
    projectId: string,
    params?: EngineeringAnalyticsDeliverySummaryParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/delivery_summary/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/delivery_summary/`
}

/**
 * Delivery and CI friction for one author or one GitHub team over a window (date_from default -30d), each figure next to the same figure over the whole repository: CI spend per merged PR, ready to merged split at the first approval, pushes after approval, merge-queue attempts, and lead time to deploy. Bots and drafts are excluded. Figures whose optional source isn't synced are null and flagged.
 */
export const engineeringAnalyticsDeliverySummary = async (
    projectId: string,
    params?: EngineeringAnalyticsDeliverySummaryParams,
    options?: RequestInit
): Promise<DeliverySummaryApi> => {
    return apiMutator<DeliverySummaryApi>(getEngineeringAnalyticsDeliverySummaryUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsDepotCiUsageUrl = (
    projectId: string,
    params?: EngineeringAnalyticsDepotCiUsageParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/depot_ci_usage/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/depot_ci_usage/`
}

/**
 * Depot CI run time and estimated cost over a window (default -7d), one entry per synced Depot source. Unlike the workflow and cost reads, it counts hand-off jobs, because Depot bills them. Empty when no Depot source is synced.
 */
export const engineeringAnalyticsDepotCiUsage = async (
    projectId: string,
    params?: EngineeringAnalyticsDepotCiUsageParams,
    options?: RequestInit
): Promise<DepotCIRepoUsageApi[]> => {
    return apiMutator<DepotCIRepoUsageApi[]>(getEngineeringAnalyticsDepotCiUsageUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsDoraUrl = (projectId: string, params?: EngineeringAnalyticsDoraParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        const explodeParameters = ['environment']

        if (Array.isArray(value) && explodeParameters.includes(key)) {
            value.forEach((v) => {
                normalizedParams.append(key, v === null ? 'null' : String(v))
            })
            return
        }

        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/dora/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/dora/`
}

/**
 * DORA-style deploy metrics over the GitHub deployments + deployment_statuses warehouse pair, each headline with its previous-window twin: deployment frequency, merge-to-deploy lead time (with a per-bucket box-plot series), and honest proxies for change failure rate and time to restore (deploy-status based: no incident data is linked). deploy_data_available is false when the deploy tables aren't synced.
 */
export const engineeringAnalyticsDora = async (
    projectId: string,
    params?: EngineeringAnalyticsDoraParams,
    options?: RequestInit
): Promise<DoraOverviewApi> => {
    return apiMutator<DoraOverviewApi>(getEngineeringAnalyticsDoraUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsEnableUrl = (projectId: string) => {
    return `/api/projects/${projectId}/engineering_analytics/enable/`
}

/**
 * Enable engineering analytics for this project. Creates the project's managed warehouse views and opts it into the background work (view sync after each GitHub or Depot load, the daily test census, CI failure log collection). Safe to call again: an enabled project stays enabled.
 */
export const engineeringAnalyticsEnable = async (projectId: string, options?: RequestInit): Promise<void> => {
    return apiMutator<void>(getEngineeringAnalyticsEnableUrl(projectId), {
        ...options,
        method: 'POST',
    })
}

export const getEngineeringAnalyticsFlakyTestsUrl = (
    projectId: string,
    params?: EngineeringAnalyticsFlakyTestsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/flaky_tests/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/flaky_tests/`
}

/**
 * The active test-health queue: pytest and Jest tests worth acting on now, from the per-test CI spans, over a window (default -7d, maximum 30 days). Evidence is counted per CI run, never per span or run attempt. A test is a 'confirmed_flake' when one commit both failed and passed it (a 'Re-run failed jobs' attempt went green, or an in-job retry recovered it); 'quarantined' when a tolerated failure is recorded while it is masked; otherwise 'suspected_regression'. It qualifies on any same-commit recovery, any master/main failure, a quarantined failure, or failures on at least min_failed_prs distinct PRs. Counts are absolute, never rates: CI emits every failure but omits ordinary passing spans, so there is no execution denominator. 'suspected_regression' means no recovery was recorded in this data, not that the test never flakes.
 */
export const engineeringAnalyticsFlakyTests = async (
    projectId: string,
    params?: EngineeringAnalyticsFlakyTestsParams,
    options?: RequestInit
): Promise<FlakyTestListApi> => {
    return apiMutator<FlakyTestListApi>(getEngineeringAnalyticsFlakyTestsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsJobAggregatesUrl = (
    projectId: string,
    params: EngineeringAnalyticsJobAggregatesParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/job_aggregates/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/job_aggregates/`
}

/**
 * Per-job aggregates for one workflow over a window (default -30d), one row per de-sharded job name (matrix shards aggregate together), busiest first: queue p50, duration p50/p95, failure rate, retry pressure, run share (below 1.0 = conditional job), and billable cost. Optionally scope to a single git branch via `branch` or one run group via `run_scope`. Jobs always need their run as context: this is the aggregate view; use workflow_jobs for one run's jobs. Empty when the job-level source isn't synced.
 */
export const engineeringAnalyticsJobAggregates = async (
    projectId: string,
    params: EngineeringAnalyticsJobAggregatesParams,
    options?: RequestInit
): Promise<WorkflowJobAggregateApi[]> => {
    return apiMutator<WorkflowJobAggregateApi[]>(getEngineeringAnalyticsJobAggregatesUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsJobLogInsightsUrl = (
    projectId: string,
    params: EngineeringAnalyticsJobLogInsightsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/job_log_insights/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/job_log_insights/`
}

/**
 * What one GitHub Actions job's log says it did: cache restores (hit, older cache, miss, restore failed) and migrations applied, for the job and per step. Reads the log from GitHub on demand. Only a completed job's answer is cached. `log_read` is false, never an error, when there is no log to read: a Depot CI job, a job the source does not hold, an expired log, or a failed fetch.
 */
export const engineeringAnalyticsJobLogInsights = async (
    projectId: string,
    params: EngineeringAnalyticsJobLogInsightsParams,
    options?: RequestInit
): Promise<JobLogInsightsApi> => {
    return apiMutator<JobLogInsightsApi>(getEngineeringAnalyticsJobLogInsightsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsLlmSpendCoverageUrl = (
    projectId: string,
    params?: EngineeringAnalyticsLlmSpendCoverageParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/llm_spend_coverage/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/llm_spend_coverage/`
}

/**
 * How much of a repository's agent LLM spend in a window (date_from default -30d) the pull request attribution reaches: the cost and count of $ai_generation events stamped with the repository, and the part credited to any pull request.
 */
export const engineeringAnalyticsLlmSpendCoverage = async (
    projectId: string,
    params?: EngineeringAnalyticsLlmSpendCoverageParams,
    options?: RequestInit
): Promise<LLMSpendCoverageApi> => {
    return apiMutator<LLMSpendCoverageApi>(getEngineeringAnalyticsLlmSpendCoverageUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsMasterFailuresUrl = (
    projectId: string,
    params?: EngineeringAnalyticsMasterFailuresParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/master_failures/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/master_failures/`
}

/**
 * Default-branch failures over a window (default -24h), grouped error-tracking style by (workflow, de-sharded failing job) with a run count and first/last seen, newest group first. `branch` overrides the detected default branch. PR-branch failures are deliberately excluded: at monorepo volume a flat feed is a firehose; those surface per PR. Groups degrade to workflow level (failed_job '') when the job-level source isn't synced.
 */
export const engineeringAnalyticsMasterFailures = async (
    projectId: string,
    params?: EngineeringAnalyticsMasterFailuresParams,
    options?: RequestInit
): Promise<MasterFailureGroupApi[]> => {
    return apiMutator<MasterFailureGroupApi[]>(getEngineeringAnalyticsMasterFailuresUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPrCostUrl = (projectId: string, params: EngineeringAnalyticsPrCostParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pr_cost/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pr_cost/`
}

/**
 * Estimated CI cost for a pull request, summed over the jobs of all its workflow runs. Billable self-hosted Linux runners only: provider-hosted (free GitHub-hosted) and non-Linux jobs are excluded. Every figure is zero/null with `jobs_available` false when the job-level source isn't synced yet. `llm_spend` carries the agent LLM token spend attributed to the PR by git branch, or null when no `$ai_generation` event matched.
 */
export const engineeringAnalyticsPrCost = async (
    projectId: string,
    params: EngineeringAnalyticsPrCostParams,
    options?: RequestInit
): Promise<PRCostSummaryApi> => {
    return apiMutator<PRCostSummaryApi>(getEngineeringAnalyticsPrCostUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPrLifecycleUrl = (
    projectId: string,
    params: EngineeringAnalyticsPrLifecycleParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pr_lifecycle/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pr_lifecycle/`
}

/**
 * The timeline of a single pull request: header plus ordered events (opened, CI started/finished, merged or closed). Use this to answer 'where is this PR stuck and what happened to it'. This is a partial view: review and comment events are not yet available.
 */
export const engineeringAnalyticsPrLifecycle = async (
    projectId: string,
    params: EngineeringAnalyticsPrLifecycleParams,
    options?: RequestInit
): Promise<PRLifecycleApi> => {
    return apiMutator<PRLifecycleApi>(getEngineeringAnalyticsPrLifecycleUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPrRunsUrl = (projectId: string, params: EngineeringAnalyticsPrRunsParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pr_runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pr_runs/`
}

/**
 * Every workflow run attributed to a pull request, across all its commits (grouped by head SHA client-side), newest first. Run-level only.
 */
export const engineeringAnalyticsPrRuns = async (
    projectId: string,
    params: EngineeringAnalyticsPrRunsParams,
    options?: RequestInit
): Promise<WorkflowRunDetailApi[]> => {
    return apiMutator<WorkflowRunDetailApi[]>(getEngineeringAnalyticsPrRunsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPullRequestFrictionUrl = (
    projectId: string,
    params: EngineeringAnalyticsPullRequestFrictionParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pull_request_friction/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pull_request_friction/`
}

/**
 * One merged pull request's friction as a multiple of the typical pull request, with the counts behind it: red CI by cause, re-runs that failed again, CI time per push, the wait for the first approval, merge-queue time and failed queue attempts, and rework. Covers pull requests merged in the last 30 days.
 */
export const engineeringAnalyticsPullRequestFriction = async (
    projectId: string,
    params: EngineeringAnalyticsPullRequestFrictionParams,
    options?: RequestInit
): Promise<PullRequestFrictionDetailApi> => {
    return apiMutator<PullRequestFrictionDetailApi>(getEngineeringAnalyticsPullRequestFrictionUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPullRequestTimelinesUrl = (
    projectId: string,
    params?: EngineeringAnalyticsPullRequestTimelinesParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pull_request_timelines/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pull_request_timelines/`
}

/**
 * Pull requests as timelines of what each waited on from ready for review to merge or now: review, CI, red checks by what turned them green, and the merge queue. Scope to one author or one GitHub team (open PRs plus PRs merged in the window, date_from default -30d), or to one pull request with pr_number and repo.
 */
export const engineeringAnalyticsPullRequestTimelines = async (
    projectId: string,
    params?: EngineeringAnalyticsPullRequestTimelinesParams,
    options?: RequestInit
): Promise<PullRequestTimelinesApi> => {
    return apiMutator<PullRequestTimelinesApi>(getEngineeringAnalyticsPullRequestTimelinesUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsPullRequestsUrl = (
    projectId: string,
    params?: EngineeringAnalyticsPullRequestsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/pull_requests/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/pull_requests/`
}

/**
 * Open pull requests plus any merged or closed since date_from (default -30d), newest first, each with its head-SHA CI rollup. Pass state to list one state only. The list is paged by limit and offset; when more match, `truncated` is true and the ci_cards counts can exceed it. open_to_merge_seconds is coarse: it fuses draft and ready-for-review time; CI counts can lag until late completions settle. Cost and billable minutes can lag new CI by up to 5 minutes.
 */
export const engineeringAnalyticsPullRequests = async (
    projectId: string,
    params?: EngineeringAnalyticsPullRequestsParams,
    options?: RequestInit
): Promise<PullRequestListApi> => {
    return apiMutator<PullRequestListApi>(getEngineeringAnalyticsPullRequestsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsQuarantineUrl = (
    projectId: string,
    params?: EngineeringAnalyticsQuarantineParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/quarantine/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/quarantine/`
}

/**
 * The repository's checked-in .test_quarantine.json: flaky tests temporarily quarantined with a hard expiry, classified by urgency (overdue, in grace, expiring soon, active). `available` is false when the repo has no quarantine file: that is not an error. Parsing is fail-open: malformed entries are reported in parse_errors while well-formed ones are kept.
 * @summary Flaky-test quarantine file
 */
export const engineeringAnalyticsQuarantine = async (
    projectId: string,
    params?: EngineeringAnalyticsQuarantineParams,
    options?: RequestInit
): Promise<QuarantineFileApi> => {
    return apiMutator<QuarantineFileApi>(getEngineeringAnalyticsQuarantineUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsQuarantineRequestUrl = (projectId: string) => {
    return `/api/projects/${projectId}/engineering_analytics/quarantine/request/`
}

/**
 * Opens a pull request that edits the repository's checked-in .test_quarantine.json and, for a new quarantine, opens a tracking issue that the PR links but does not close. The file stays the source of truth that CI enforces; this never bypasses it. A quarantine only affects CI runs that start after the PR merges.
 * @summary Quarantine, extend, or unquarantine a flaky test
 */
export const engineeringAnalyticsQuarantineRequest = async (
    projectId: string,
    quarantineRequestApi: QuarantineRequestApi,
    options?: RequestInit
): Promise<QuarantineRequestResultApi> => {
    return apiMutator<QuarantineRequestResultApi>(getEngineeringAnalyticsQuarantineRequestUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(quarantineRequestApi),
    })
}

export const getEngineeringAnalyticsRepoOverviewUrl = (
    projectId: string,
    params?: EngineeringAnalyticsRepoOverviewParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/repo_overview/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/repo_overview/`
}

/**
 * Repo-level headline aggregates over a window (default -30d): run count, conclusive-run success rate, re-run cycles, merged-PR count (bots included), reverting-PR count and revert share (merges whose title names a revert, over all merges), median PR open-to-merge (bots and drafts excluded; coarse: draft and ready time fused), median time-to-green, billable minutes + estimated cost (with the merge-queue slice of billable minutes broken out), and merge-queue landing stats (queue-landed merges, first-gate-to-merge median and p90, gate attempts, failed-gate share): each with its equal-length previous-window twin so a caller can render honest deltas. Also carries the detected default branch and its completed-run history series (skippable via include_series=false). Cost figures are null until the job-level source is synced.
 */
export const engineeringAnalyticsRepoOverview = async (
    projectId: string,
    params?: EngineeringAnalyticsRepoOverviewParams,
    options?: RequestInit
): Promise<RepoOverviewApi> => {
    return apiMutator<RepoOverviewApi>(getEngineeringAnalyticsRepoOverviewUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsRepoRunActivityUrl = (
    projectId: string,
    params?: EngineeringAnalyticsRepoRunActivityParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/repo_run_activity/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/repo_run_activity/`
}

/**
 * Default-branch health as compact chart points over a window (default -30d), newest first, for the repo-hub run-activity chart. All of a commit's workflow runs are collapsed into ONE point per commit (head SHA): its earliest workflow start, wall-clock duration until the last workflow settled (null while any is still running), and an overall conclusion that is 'failure' if any workflow decisively failed, else 'success' when at least one passed, else 'neutral'. `branch` overrides the detected default branch. `truncated` is true when more commits matched than the cap, so the chart covers only the most recent commits.
 */
export const engineeringAnalyticsRepoRunActivity = async (
    projectId: string,
    params?: EngineeringAnalyticsRepoRunActivityParams,
    options?: RequestInit
): Promise<WorkflowRunActivityApi> => {
    return apiMutator<WorkflowRunActivityApi>(getEngineeringAnalyticsRepoRunActivityUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsResolveBranchUrl = (
    projectId: string,
    params: EngineeringAnalyticsResolveBranchParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/resolve_branch/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/resolve_branch/`
}

/**
 * Resolve a git branch to the pull request(s) it belongs to: the cross-product link seam so another product (the LLM analytics UI) can turn a git branch into a PR detail link. Matches the PR's head ref, open PRs first then most recently updated. Pass `timestamp` (the trace's capture time) to prefer the PR that was active at that moment when a branch name has been reused across PRs. `branch` is required. Returns a possibly-empty, possibly-multi list: an empty list is a valid 200 (the caller renders a plain chip).
 */
export const engineeringAnalyticsResolveBranch = async (
    projectId: string,
    params: EngineeringAnalyticsResolveBranchParams,
    options?: RequestInit
): Promise<BranchPRMatchApi[]> => {
    return apiMutator<BranchPRMatchApi[]>(getEngineeringAnalyticsResolveBranchUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsRevertOutcomesUrl = (
    projectId: string,
    params?: EngineeringAnalyticsRevertOutcomesParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/revert_outcomes/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/revert_outcomes/`
}

/**
 * How many pull requests merged in the window were later reverted, split by how each was authored and by who approved it, with the list of reverted pull requests. A revert is linked to the pull request it undid through the 'Reverts #N' line in the revert's description, so a revert without that line is not counted. Pull requests that are themselves reverts are left out of every count.
 */
export const engineeringAnalyticsRevertOutcomes = async (
    projectId: string,
    params?: EngineeringAnalyticsRevertOutcomesParams,
    options?: RequestInit
): Promise<RevertOutcomesApi> => {
    return apiMutator<RevertOutcomesApi>(getEngineeringAnalyticsRevertOutcomesUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsRunFailureLogsUrl = (
    projectId: string,
    params: EngineeringAnalyticsRunFailureLogsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/run_failure_logs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/run_failure_logs/`
}

/**
 * The thinned CI failure logs of one workflow run, grouped by failed job: the run-scoped twin of ci_failure_logs for surfaces that aren't PR-scoped (default-branch failures, the run page). logs_available is false when the run didn't fail or its logs aged out of the short Logs retention.
 */
export const engineeringAnalyticsRunFailureLogs = async (
    projectId: string,
    params: EngineeringAnalyticsRunFailureLogsParams,
    options?: RequestInit
): Promise<RunFailureLogsApi> => {
    return apiMutator<RunFailureLogsApi>(getEngineeringAnalyticsRunFailureLogsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsSourcesUrl = (projectId: string) => {
    return `/api/projects/${projectId}/engineering_analytics/sources/`
}

/**
 * The team's selectable GitHub repositories, oldest source first: one entry per repository a source is configured to sync, so a source syncing several repositories appears once per repo. Populate a repo picker from this and pass a chosen entry's `id` back as `source_id` and its `repo` back as `repo` to the other endpoints. Includes repositories whose tables aren't fully synced yet.
 */
export const engineeringAnalyticsSources = async (
    projectId: string,
    options?: RequestInit
): Promise<GitHubSourceApi[]> => {
    return apiMutator<GitHubSourceApi[]>(getEngineeringAnalyticsSourcesUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsTeamCiActivityUrl = (
    projectId: string,
    params: EngineeringAnalyticsTeamCiActivityParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/team_ci_activity/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/team_ci_activity/`
}

/**
 * One owning team's CI test activity: per-test current-vs-prior signal pairs (the before/after comparison) over the window and its equal-length prior twin. Signal = runs where an owned test failed, errored, or a retry recovered it. Counts are absolute, never rates: CI emits every failure but omits ordinary passing spans, so there is no execution denominator. 'suspected_regression' means no recovery was recorded in this data, not that the test never flakes.
 */
export const engineeringAnalyticsTeamCiActivity = async (
    projectId: string,
    params: EngineeringAnalyticsTeamCiActivityParams,
    options?: RequestInit
): Promise<TeamCIActivityApi> => {
    return apiMutator<TeamCIActivityApi>(getEngineeringAnalyticsTeamCiActivityUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsTeamCiHealthUrl = (
    projectId: string,
    params?: EngineeringAnalyticsTeamCiHealthParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/team_ci_health/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/team_ci_health/`
}

/**
 * Per-owning-team rollup of the CI test surfaces each team owns, over the same run evidence as flaky_tests and with the same meaning of flaky: flaky_test_count is owned tests one commit was seen both failing and passing in the window, regression_test_count is owned tests that failed with no such proof and still hit the blast-radius bar, plus failed/recovery/quarantined run counts. Each has an equal-length previous-window twin for honest deltas. Ownership is stamped on the spans at CI emission time from the repo's ownership map (the distributed owners.yaml files); unstamped spans aggregate under the literal team 'unowned', and a re-stamped test lands under its latest owner only. Each row also carries test_file_count (the daily owners.yaml census denominator, with a window-start twin) and merged_pr_count (merged PRs by the team's members, bots excluded); teams with census counts but no CI signal appear with zero signal counts and a null last_seen_at. Teams are organizational owners of code surfaces, never authors. Counts are absolute, never rates: CI emits every failure but omits ordinary passing spans, so there is no execution denominator. 'suspected_regression' means no recovery was recorded in this data, not that the test never flakes.
 */
export const engineeringAnalyticsTeamCiHealth = async (
    projectId: string,
    params?: EngineeringAnalyticsTeamCiHealthParams,
    options?: RequestInit
): Promise<TeamCIHealthListApi> => {
    return apiMutator<TeamCIHealthListApi>(getEngineeringAnalyticsTeamCiHealthUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsTeamMergeTrendUrl = (
    projectId: string,
    params: EngineeringAnalyticsTeamMergeTrendParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/team_merge_trend/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/team_merge_trend/`
}

/**
 * One team's daily time-to-merge trend: the median and average open→merge seconds over the PRs the team's members merged each day (PR author login → GitHub org team membership). Team-level aggregates only, never per-member figures or cross-team rankings. Timing is the coarse open→merge (draft + review time combined); bots are excluded. Requires the GitHub source's team_members snapshot; has_membership_data is false without it.
 */
export const engineeringAnalyticsTeamMergeTrend = async (
    projectId: string,
    params: EngineeringAnalyticsTeamMergeTrendParams,
    options?: RequestInit
): Promise<TeamMergeTrendApi> => {
    return apiMutator<TeamMergeTrendApi>(getEngineeringAnalyticsTeamMergeTrendUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsTrunkQuarantineUrl = (
    projectId: string,
    params?: EngineeringAnalyticsTrunkQuarantineParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/trunk_quarantine/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/trunk_quarantine/`
}

/**
 * The standing Trunk quarantine debt: every test Trunk currently quarantines (failures suppressed in CI), attributed to the team that owns its file in the repository, aged against a TTL, and rolled up per team with the most indebted first. A quarantine only masks a test; it never fixes it, so this is the work queue of tests someone still has to repair or delete. `available` is false when no TrunkIo source has the QuarantinedTests endpoint synced: that is not an error.
 * @summary Trunk quarantine debt by owning team
 */
export const engineeringAnalyticsTrunkQuarantine = async (
    projectId: string,
    params?: EngineeringAnalyticsTrunkQuarantineParams,
    options?: RequestInit
): Promise<TrunkQuarantineDebtApi> => {
    return apiMutator<TrunkQuarantineDebtApi>(getEngineeringAnalyticsTrunkQuarantineUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowHealthUrl = (
    projectId: string,
    params?: EngineeringAnalyticsWorkflowHealthParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_health/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_health/`
}

/**
 * Per-workflow CI health over a window (default last 24 hours, maximum 366 days): run count, success rate, p50/p95 duration, last failure time, latest-run status, and a zero-filled run history bucketed by hour/day/week to fit the window. Success rate covers runs that succeeded or ended in a decisive failure. Skipped, cancelled, neutral, and action-required runs are excluded. p50/p95 are over successful runs only, so cancelled (superseded) and failed runs never bias the duration trend. Runs under 10 seconds that did no work are excluded when longer successful runs exist. An all-fast workflow uses every successful run. Optionally scope to a single git branch via `branch`, to one workflow via `workflow_name`, or to one run group via `run_scope` (default_branch, pull_request, merge_queue). Use this for 'is CI getting slower' and 'which workflow is the long pole'; compare two windows to get a trend.
 */
export const engineeringAnalyticsWorkflowHealth = async (
    projectId: string,
    params?: EngineeringAnalyticsWorkflowHealthParams,
    options?: RequestInit
): Promise<WorkflowHealthItemApi[]> => {
    return apiMutator<WorkflowHealthItemApi[]>(getEngineeringAnalyticsWorkflowHealthUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowJobsUrl = (
    projectId: string,
    params: EngineeringAnalyticsWorkflowJobsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_jobs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_jobs/`
}

/**
 * Jobs of a single workflow run attempt, with per-job duration, runner tier, and estimated cost. Scoped to one run_attempt (the latest unless specified) so a re-run's attempts don't merge. Returns an empty list when the job-level source isn't synced yet. An unknown run returns 404, unless the request passes both run_attempt and ci_engine, which skips the run lookup.
 */
export const engineeringAnalyticsWorkflowJobs = async (
    projectId: string,
    params: EngineeringAnalyticsWorkflowJobsParams,
    options?: RequestInit
): Promise<WorkflowJobApi[]> => {
    return apiMutator<WorkflowJobApi[]>(getEngineeringAnalyticsWorkflowJobsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowRunUrl = (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_run/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_run/`
}

/**
 * A single workflow run: status, conclusion, duration, branch, attempt, and the attributed pull request. Run-level only: per-job and per-step detail are not tracked yet.
 */
export const engineeringAnalyticsWorkflowRun = async (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunParams,
    options?: RequestInit
): Promise<WorkflowRunDetailApi> => {
    return apiMutator<WorkflowRunDetailApi>(getEngineeringAnalyticsWorkflowRunUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowRunActivityUrl = (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunActivityParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_run_activity/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_run_activity/`
}

/**
 * Compact per-run points for a single workflow over a window (date_from default -30d), newest first, for the run-activity chart: each run's start time, duration, conclusion, branch, and attributed PR. Optionally scope to a single git branch via `branch` or one run group via `run_scope`, matching workflow_runs. Leaner and higher-capped than workflow_runs so the chart spans the full window even on busy workflows; `truncated` is true when the cap is hit, so the chart covers only the most recent runs.
 */
export const engineeringAnalyticsWorkflowRunActivity = async (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunActivityParams,
    options?: RequestInit
): Promise<WorkflowRunActivityApi> => {
    return apiMutator<WorkflowRunActivityApi>(getEngineeringAnalyticsWorkflowRunActivityUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowRunnerCostsUrl = (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunnerCostsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_runner_costs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_runner_costs/`
}

/**
 * A workflow's estimated CI cost broken down by runner tier over a window (date_from default -30d), highest spend first. Optionally scope to a single git branch via `branch` or one run group via `run_scope`. Returns an empty list when the job-level source isn't synced.
 */
export const engineeringAnalyticsWorkflowRunnerCosts = async (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunnerCostsParams,
    options?: RequestInit
): Promise<WorkflowRunnerCostApi[]> => {
    return apiMutator<WorkflowRunnerCostApi[]>(getEngineeringAnalyticsWorkflowRunnerCostsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getEngineeringAnalyticsWorkflowRunsUrl = (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunsParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/engineering_analytics/workflow_runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/engineering_analytics/workflow_runs/`
}

/**
 * Runs of a single workflow within a repo over a window (date_from default -30d), newest first. Optionally scope to a single git branch via `branch` or to one run group via `run_scope`. Each row is run-level: per-job and per-step detail are not tracked yet. Use this as the GitHub 'workflow' page between the workflow list and a single run.
 */
export const engineeringAnalyticsWorkflowRuns = async (
    projectId: string,
    params: EngineeringAnalyticsWorkflowRunsParams,
    options?: RequestInit
): Promise<WorkflowRunDetailApi[]> => {
    return apiMutator<WorkflowRunDetailApi[]>(getEngineeringAnalyticsWorkflowRunsUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}
