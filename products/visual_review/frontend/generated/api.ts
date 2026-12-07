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
    AddSnapshotsInputApi,
    AddSnapshotsResultApi,
    ApproveRunRequestInputApi,
    BaselineOverviewApi,
    ClearRunRequestInputApi,
    CompleteRunInputApi,
    CreateRepoInputApi,
    CreateRunInputApi,
    CreateRunResultApi,
    DecisionResultApi,
    FinalizeResultApi,
    FinalizeRunRequestInputApi,
    FlakinessOverviewApi,
    LiftOnMergeInputApi,
    MarkToleratedInputApi,
    NoRunNeededInputApi,
    NoRunNeededResultApi,
    PaginatedQuarantinedIdentifierEntryListApi,
    PaginatedRepoListApi,
    PaginatedRunListApi,
    PaginatedSnapshotHistoryEntryListApi,
    PaginatedSnapshotListApi,
    PaginatedToleratedHashEntryListApi,
    PatchedUpdateRepoRequestInputApi,
    QuarantineInputApi,
    QuarantineLiftEntryApi,
    QuarantinedIdentifierEntryApi,
    RecomputeResultApi,
    RejectRunRequestInputApi,
    RepoApi,
    ReviewStateCountsApi,
    RunApi,
    SnapshotApi,
    TolerationPileupsApi,
    UnquarantineQueryApi,
    VisualReviewReposListParams,
    VisualReviewReposQuarantineListParams,
    VisualReviewReposRunsListParams,
    VisualReviewReposSnapshotsListParams,
    VisualReviewReposThumbnailsRetrieveParams,
    VisualReviewReposTolerationPileupsRetrieveParams,
    VisualReviewRunsListParams,
    VisualReviewRunsSnapshotHistoryListParams,
    VisualReviewRunsSnapshotsListParams,
    VisualReviewRunsToleratedHashesListParams,
} from './api.schemas'

export const getVisualReviewReposListUrl = (projectId: string, params?: VisualReviewReposListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/`
}

/**
 * List all projects for the team.
 */
export const visualReviewReposList = async (
    projectId: string,
    params?: VisualReviewReposListParams,
    options?: RequestInit
): Promise<PaginatedRepoListApi> => {
    return apiMutator<PaginatedRepoListApi>(getVisualReviewReposListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/visual_review/repos/`
}

/**
 * Create a new repo.
 */
export const visualReviewReposCreate = async (
    projectId: string,
    createRepoInputApi: CreateRepoInputApi,
    options?: RequestInit
): Promise<RepoApi> => {
    return apiMutator<RepoApi>(getVisualReviewReposCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(createRepoInputApi),
    })
}

export const getVisualReviewReposRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/`
}

/**
 * Get a repo by ID.
 */
export const visualReviewReposRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<RepoApi> => {
    return apiMutator<RepoApi>(getVisualReviewReposRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposPartialUpdateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/`
}

/**
 * Update a repo's settings.
 */
export const visualReviewReposPartialUpdate = async (
    projectId: string,
    id: string,
    patchedUpdateRepoRequestInputApi?: PatchedUpdateRepoRequestInputApi,
    options?: RequestInit
): Promise<RepoApi> => {
    return apiMutator<RepoApi>(getVisualReviewReposPartialUpdateUrl(projectId, id), {
        ...options,
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(patchedUpdateRepoRequestInputApi),
    })
}

export const getVisualReviewReposBaselinesRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/baselines/`
}

/**
 * Snapshots overview for a repo: every identifier with a current baseline (latest non-superseded master/main run per run_type), plus tolerate counts, active quarantine state, and a 30-day stability sparkline. Capped at 7500 entries — sets `truncated` and returns the most recently active when exceeded. Filtering / faceting / search are all done client-side; this endpoint takes no filter query params.
 */
export const visualReviewReposBaselinesRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<BaselineOverviewApi> => {
    return apiMutator<BaselineOverviewApi>(getVisualReviewReposBaselinesRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposFlakinessRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/flakiness/`
}

/**
 * Snapshots in a repo whose rendering cannot be trusted: those that failed the gate on a recent default-branch run, those whose absorbed diff is close to the threshold, and those under an active quarantine. Small absorbed diffs well under the threshold are omitted, as is everything else, so this is far smaller than the baselines universe; `totals.tracked` gives the full denominator. Each entry carries the share of the last 7 days of default-branch runs that failed the gate (`hard_rate`) and the share a toleration absorbed (`soft_rate`), plus `headroom`, the fraction of the diff threshold its worst absorbed run leaves free. Capped at 2000 entries, which sets `truncated`. Filtering, faceting and search are done client-side; this endpoint takes no filter query params.
 */
export const visualReviewReposFlakinessRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<FlakinessOverviewApi> => {
    return apiMutator<FlakinessOverviewApi>(getVisualReviewReposFlakinessRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposQuarantineListUrl = (
    projectId: string,
    id: string,
    params?: VisualReviewReposQuarantineListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/${id}/quarantine/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/${id}/quarantine/`
}

/**
 * List quarantined identifiers. Without filter: active only. With identifier: full history.
 */
export const visualReviewReposQuarantineList = async (
    projectId: string,
    id: string,
    params?: VisualReviewReposQuarantineListParams,
    options?: RequestInit
): Promise<PaginatedQuarantinedIdentifierEntryListApi> => {
    return apiMutator<PaginatedQuarantinedIdentifierEntryListApi>(
        getVisualReviewReposQuarantineListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisualReviewReposQuarantineCreateUrl = (projectId: string, id: string, runType: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/quarantine/${runType}/`
}

/**
 * Quarantine a snapshot identifier for a specific run type.
 */
export const visualReviewReposQuarantineCreate = async (
    projectId: string,
    id: string,
    runType: string,
    quarantineInputApi: QuarantineInputApi,
    options?: RequestInit
): Promise<QuarantinedIdentifierEntryApi> => {
    return apiMutator<QuarantinedIdentifierEntryApi>(getVisualReviewReposQuarantineCreateUrl(projectId, id, runType), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(quarantineInputApi),
    })
}

export const getVisualReviewReposQuarantineExpireCreateUrl = (projectId: string, id: string, runType: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${id}/quarantine/${runType}/expire/`
}

/**
 * Expire all active quarantine entries for an identifier.
 */
export const visualReviewReposQuarantineExpireCreate = async (
    projectId: string,
    id: string,
    runType: string,
    unquarantineQueryApi: UnquarantineQueryApi,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisualReviewReposQuarantineExpireCreateUrl(projectId, id, runType), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(unquarantineQueryApi),
    })
}

export const getVisualReviewReposThumbnailsRetrieveUrl = (
    projectId: string,
    id: string,
    identifier: string,
    params?: VisualReviewReposThumbnailsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/${id}/thumbnails/${identifier}/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/${id}/thumbnails/${identifier}/`
}

/**
 * Serve a snapshot thumbnail by identifier. Returns WebP with ETag caching.
 */
export const visualReviewReposThumbnailsRetrieve = async (
    projectId: string,
    id: string,
    identifier: string,
    params?: VisualReviewReposThumbnailsRetrieveParams,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisualReviewReposThumbnailsRetrieveUrl(projectId, id, identifier, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposTolerationPileupsRetrieveUrl = (
    projectId: string,
    id: string,
    params?: VisualReviewReposTolerationPileupsRetrieveParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/${id}/toleration-pileups/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/${id}/toleration-pileups/`
}

/**
 * Snapshots that keep getting tolerated, counted across baselines, most manual tolerations first. A toleration accepts one exact rendering, so a snapshot that keeps needing them renders differently from run to run, and the fix belongs in the story. With no parameters this is the weekly debt digest's rule (3 or more tolerations by a person or agent in 30 days), except that quarantined snapshots are kept and marked with `is_quarantined`. The list is small and returns fast; start here to find flaky stories worth fixing, then read one snapshot's history with the per-snapshot tools.
 */
export const visualReviewReposTolerationPileupsRetrieve = async (
    projectId: string,
    id: string,
    params?: VisualReviewReposTolerationPileupsRetrieveParams,
    options?: RequestInit
): Promise<TolerationPileupsApi> => {
    return apiMutator<TolerationPileupsApi>(getVisualReviewReposTolerationPileupsRetrieveUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposRunsListUrl = (
    projectId: string,
    repoId: string,
    params?: VisualReviewReposRunsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/${repoId}/runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/${repoId}/runs/`
}

/**
 * List runs in this repo, optionally filtered by review state and free-text search.
 */
export const visualReviewReposRunsList = async (
    projectId: string,
    repoId: string,
    params?: VisualReviewReposRunsListParams,
    options?: RequestInit
): Promise<PaginatedRunListApi> => {
    return apiMutator<PaginatedRunListApi>(getVisualReviewReposRunsListUrl(projectId, repoId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposRunsCountsRetrieveUrl = (projectId: string, repoId: string) => {
    return `/api/projects/${projectId}/visual_review/repos/${repoId}/runs/counts/`
}

/**
 * Review state counts for runs in this repo.
 */
export const visualReviewReposRunsCountsRetrieve = async (
    projectId: string,
    repoId: string,
    options?: RequestInit
): Promise<ReviewStateCountsApi> => {
    return apiMutator<ReviewStateCountsApi>(getVisualReviewReposRunsCountsRetrieveUrl(projectId, repoId), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewReposSnapshotsListUrl = (
    projectId: string,
    repoId: string,
    runType: string,
    identifier: string,
    params?: VisualReviewReposSnapshotsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/repos/${repoId}/snapshots/${runType}/${identifier}/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/repos/${repoId}/snapshots/${runType}/${identifier}/`
}

/**
 * Deduped baseline timeline for a snapshot identity. Newest first.
 */
export const visualReviewReposSnapshotsList = async (
    projectId: string,
    repoId: string,
    runType: string,
    identifier: string,
    params?: VisualReviewReposSnapshotsListParams,
    options?: RequestInit
): Promise<PaginatedSnapshotHistoryEntryListApi> => {
    return apiMutator<PaginatedSnapshotHistoryEntryListApi>(
        getVisualReviewReposSnapshotsListUrl(projectId, repoId, runType, identifier, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisualReviewRunsListUrl = (projectId: string, params?: VisualReviewRunsListParams) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/runs/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/runs/`
}

/**
 * List runs for the team, optionally filtered by review state, PR number, commit SHA, branch, or free-text search.
 */
export const visualReviewRunsList = async (
    projectId: string,
    params?: VisualReviewRunsListParams,
    options?: RequestInit
): Promise<PaginatedRunListApi> => {
    return apiMutator<PaginatedRunListApi>(getVisualReviewRunsListUrl(projectId, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewRunsCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/visual_review/runs/`
}

/**
 * Create a new run from a CI manifest.
 */
export const visualReviewRunsCreate = async (
    projectId: string,
    createRunInputApi: CreateRunInputApi,
    options?: RequestInit
): Promise<CreateRunResultApi> => {
    return apiMutator<CreateRunResultApi>(getVisualReviewRunsCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(createRunInputApi),
    })
}

export const getVisualReviewRunsRetrieveUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/`
}

/**
 * Get run status and summary.
 */
export const visualReviewRunsRetrieve = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<RunApi> => {
    return apiMutator<RunApi>(getVisualReviewRunsRetrieveUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewRunsAddSnapshotsCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/add-snapshots/`
}

/**
 * Add a batch of snapshots to a pending run (shard-based flow).
 */
export const visualReviewRunsAddSnapshotsCreate = async (
    projectId: string,
    id: string,
    addSnapshotsInputApi: AddSnapshotsInputApi,
    options?: RequestInit
): Promise<AddSnapshotsResultApi> => {
    return apiMutator<AddSnapshotsResultApi>(getVisualReviewRunsAddSnapshotsCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(addSnapshotsInputApi),
    })
}

export const getVisualReviewRunsApproveCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/approve/`
}

/**
 * Accept snapshots (DB only).
 *
 * Records the per-snapshot "Accept change" decision. Does not change the baseline or pass
 * the gate; call finalize on the pull request's newest run for that. In ledger mode the run
 * can be an older run of the pull request: the accept counts on every run that renders the
 * same pictures. Works on a quarantined snapshot too: finalize records or commits it, and the
 * quarantine stays.
 */
export const visualReviewRunsApproveCreate = async (
    projectId: string,
    id: string,
    approveRunRequestInputApi: ApproveRunRequestInputApi,
    options?: RequestInit
): Promise<DecisionResultApi> => {
    return apiMutator<DecisionResultApi>(getVisualReviewRunsApproveCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(approveRunRequestInputApi),
    })
}

export const getVisualReviewRunsClearCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/clear/`
}

/**
 * Undo the accept or reject of snapshots, in ledger mode, so they need review again.
 */
export const visualReviewRunsClearCreate = async (
    projectId: string,
    id: string,
    clearRunRequestInputApi: ClearRunRequestInputApi,
    options?: RequestInit
): Promise<DecisionResultApi> => {
    return apiMutator<DecisionResultApi>(getVisualReviewRunsClearCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(clearRunRequestInputApi),
    })
}

export const getVisualReviewRunsCompleteCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/complete/`
}

/**
 * Complete a run: detect removals, verify uploads, trigger diff processing.
 */
export const visualReviewRunsCompleteCreate = async (
    projectId: string,
    id: string,
    completeRunInputApi?: CompleteRunInputApi,
    options?: RequestInit
): Promise<RunApi> => {
    return apiMutator<RunApi>(getVisualReviewRunsCompleteCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(completeRunInputApi),
    })
}

export const getVisualReviewRunsFinalizeCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/finalize/`
}

/**
 * Finalize a fully-reviewed run: record or commit the accepted baseline and pass the gate.
 *
 * Succeeds only once every changed, new and removed snapshot is accepted, tolerated or
 * quarantined, and none is rejected. In ledger mode an accept made on an earlier run of the
 * pull request counts while the pictures are the same, and removals nobody rejected are
 * accepted. With approve_all=true every change nobody decided on is accepted first; a
 * rejected snapshot is never accepted. With commit_to_github=false the server returns the
 * signed baseline YAML instead of committing it.
 */
export const visualReviewRunsFinalizeCreate = async (
    projectId: string,
    id: string,
    finalizeRunRequestInputApi?: FinalizeRunRequestInputApi,
    options?: RequestInit
): Promise<FinalizeResultApi> => {
    return apiMutator<FinalizeResultApi>(getVisualReviewRunsFinalizeCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(finalizeRunRequestInputApi),
    })
}

export const getVisualReviewRunsLiftOnMergeCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/lift_on_merge/`
}

/**
 * Lift a quarantined snapshot's quarantine once this run's pull request merges. The lift applies only after a default-branch run that contains the merge renders the expected picture, and the baseline entry holds that same picture. Requesting a lift never approves a picture: approve a changed or new snapshot by identifier first. Requesting again from the same pull request replaces the pending request.
 */
export const visualReviewRunsLiftOnMergeCreate = async (
    projectId: string,
    id: string,
    liftOnMergeInputApi: LiftOnMergeInputApi,
    options?: RequestInit
): Promise<QuarantineLiftEntryApi> => {
    return apiMutator<QuarantineLiftEntryApi>(getVisualReviewRunsLiftOnMergeCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(liftOnMergeInputApi),
    })
}

export const getVisualReviewRunsQuarantineLiftsListUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/quarantine_lifts/`
}

/**
 * Every request to lift a quarantine when this run's pull request merges, newest first, in any state. Empty for a run without a pull request.
 */
export const visualReviewRunsQuarantineLiftsList = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<QuarantineLiftEntryApi[]> => {
    return apiMutator<QuarantineLiftEntryApi[]>(getVisualReviewRunsQuarantineLiftsListUrl(projectId, id), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewRunsQuarantineLiftsCancelCreateUrl = (projectId: string, id: string, requestId: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/quarantine_lifts/${requestId}/cancel/`
}

/**
 * Withdraw a pending request to lift a quarantine when this run's pull request merges.
 */
export const visualReviewRunsQuarantineLiftsCancelCreate = async (
    projectId: string,
    id: string,
    requestId: string,
    options?: RequestInit
): Promise<void> => {
    return apiMutator<void>(getVisualReviewRunsQuarantineLiftsCancelCreateUrl(projectId, id, requestId), {
        ...options,
        method: 'POST',
    })
}

export const getVisualReviewRunsRecomputeCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/recompute/`
}

/**
 * Re-evaluate quarantine and counts, update commit status, and optionally rerun the CI job.
 */
export const visualReviewRunsRecomputeCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<RecomputeResultApi> => {
    return apiMutator<RecomputeResultApi>(getVisualReviewRunsRecomputeCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisualReviewRunsRejectCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/reject/`
}

/**
 * Reject snapshots of a pull request run with a reason, in ledger mode.
 *
 * A rejected snapshot blocks finalize until the pull request renders a different picture or
 * the rejection is undone.
 */
export const visualReviewRunsRejectCreate = async (
    projectId: string,
    id: string,
    rejectRunRequestInputApi: RejectRunRequestInputApi,
    options?: RequestInit
): Promise<DecisionResultApi> => {
    return apiMutator<DecisionResultApi>(getVisualReviewRunsRejectCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(rejectRunRequestInputApi),
    })
}

export const getVisualReviewRunsReopenCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/reopen/`
}

/**
 * Reopen a finalized run, so the decisions on its pull request can change without a push.
 *
 * Only for the newest run of an open ledger-mode pull request that is not in the merge queue.
 * Takes back the approvals the finalize recorded, and the check waits for a finalize again.
 * The accepts and rejects stay as they are, so finalizing again without changes records the
 * same approvals. A reopened run whose only accepted changes are on quarantined snapshots
 * passes its check without a new finalize, and those accepted pictures do not reach the
 * baseline until the run is finalized again.
 */
export const visualReviewRunsReopenCreate = async (
    projectId: string,
    id: string,
    options?: RequestInit
): Promise<RunApi> => {
    return apiMutator<RunApi>(getVisualReviewRunsReopenCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
    })
}

export const getVisualReviewRunsSnapshotHistoryListUrl = (
    projectId: string,
    id: string,
    params: VisualReviewRunsSnapshotHistoryListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/runs/${id}/snapshot-history/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/runs/${id}/snapshot-history/`
}

/**
 * Recent change history for a snapshot identifier across runs.
 */
export const visualReviewRunsSnapshotHistoryList = async (
    projectId: string,
    id: string,
    params: VisualReviewRunsSnapshotHistoryListParams,
    options?: RequestInit
): Promise<PaginatedSnapshotHistoryEntryListApi> => {
    return apiMutator<PaginatedSnapshotHistoryEntryListApi>(
        getVisualReviewRunsSnapshotHistoryListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisualReviewRunsSnapshotsListUrl = (
    projectId: string,
    id: string,
    params?: VisualReviewRunsSnapshotsListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/runs/${id}/snapshots/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/runs/${id}/snapshots/`
}

/**
 * Get a run's snapshots with diff results and review decisions, excluding quarantined ones by default.
 */
export const visualReviewRunsSnapshotsList = async (
    projectId: string,
    id: string,
    params?: VisualReviewRunsSnapshotsListParams,
    options?: RequestInit
): Promise<PaginatedSnapshotListApi> => {
    return apiMutator<PaginatedSnapshotListApi>(getVisualReviewRunsSnapshotsListUrl(projectId, id, params), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewRunsTolerateCreateUrl = (projectId: string, id: string) => {
    return `/api/projects/${projectId}/visual_review/runs/${id}/tolerate/`
}

/**
 * Mark a changed snapshot as a known tolerated alternate.
 */
export const visualReviewRunsTolerateCreate = async (
    projectId: string,
    id: string,
    markToleratedInputApi: MarkToleratedInputApi,
    options?: RequestInit
): Promise<SnapshotApi> => {
    return apiMutator<SnapshotApi>(getVisualReviewRunsTolerateCreateUrl(projectId, id), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(markToleratedInputApi),
    })
}

export const getVisualReviewRunsToleratedHashesListUrl = (
    projectId: string,
    id: string,
    params: VisualReviewRunsToleratedHashesListParams
) => {
    const normalizedParams = new URLSearchParams()

    Object.entries(params || {}).forEach(([key, value]) => {
        if (value !== undefined) {
            normalizedParams.append(key, value === null ? 'null' : String(value))
        }
    })

    const stringifiedParams = normalizedParams.toString()

    return stringifiedParams.length > 0
        ? `/api/projects/${projectId}/visual_review/runs/${id}/tolerated-hashes/?${stringifiedParams}`
        : `/api/projects/${projectId}/visual_review/runs/${id}/tolerated-hashes/`
}

/**
 * List known tolerated hashes for a snapshot identifier.
 */
export const visualReviewRunsToleratedHashesList = async (
    projectId: string,
    id: string,
    params: VisualReviewRunsToleratedHashesListParams,
    options?: RequestInit
): Promise<PaginatedToleratedHashEntryListApi> => {
    return apiMutator<PaginatedToleratedHashEntryListApi>(
        getVisualReviewRunsToleratedHashesListUrl(projectId, id, params),
        {
            ...options,
            method: 'GET',
        }
    )
}

export const getVisualReviewRunsCountsRetrieveUrl = (projectId: string) => {
    return `/api/projects/${projectId}/visual_review/runs/counts/`
}

/**
 * Review state counts for the runs list.
 */
export const visualReviewRunsCountsRetrieve = async (
    projectId: string,
    options?: RequestInit
): Promise<ReviewStateCountsApi> => {
    return apiMutator<ReviewStateCountsApi>(getVisualReviewRunsCountsRetrieveUrl(projectId), {
        ...options,
        method: 'GET',
    })
}

export const getVisualReviewRunsSkipCreateUrl = (projectId: string) => {
    return `/api/projects/${projectId}/visual_review/runs/skip/`
}

/**
 * Report that CI decided a commit needs no visual run, so the required commit status passes.
 *
 * Does nothing when a run of the commit and run type exists, or when the repo reads its baselines from the YAML file.
 */
export const visualReviewRunsSkipCreate = async (
    projectId: string,
    noRunNeededInputApi: NoRunNeededInputApi,
    options?: RequestInit
): Promise<NoRunNeededResultApi> => {
    return apiMutator<NoRunNeededResultApi>(getVisualReviewRunsSkipCreateUrl(projectId), {
        ...options,
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...options?.headers },
        body: JSON.stringify(noRunNeededInputApi),
    })
}
