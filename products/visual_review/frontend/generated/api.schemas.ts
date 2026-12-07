/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `off` - off
 * * `preview` - preview
 * * `on` - on
 */
export type AutoQuarantineModeEnumApi = (typeof AutoQuarantineModeEnumApi)[keyof typeof AutoQuarantineModeEnumApi]

export const AutoQuarantineModeEnumApi = {
    Off: 'off',
    Preview: 'preview',
    On: 'on',
} as const

export type RepoApiBaselineFilePaths = { [key: string]: string }

export interface RepoApi {
    id: string
    team_id: number
    repo_external_id: number
    repo_full_name: string
    baseline_file_paths: RepoApiBaselineFilePaths
    enable_pr_comments: boolean
    debt_digest_enabled: boolean
    auto_quarantine_mode: AutoQuarantineModeEnumApi
    created_at: string
}

export interface PaginatedRepoListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: RepoApi[]
}

export interface CreateRepoInputApi {
    repo_full_name: string
    /** @nullable */
    repo_external_id?: number | null
}

export interface ErrorDetailApi {
    /** What went wrong and what to do next. */
    detail: string
    /** A stable code for the error, such as `lift_commit_unknown` or `rate_limited`. */
    code?: string
}

/**
 * Baseline file path per run type, with `default` for the rest. Each path is relative to the repo root, ends in `.yml` or `.yaml`, and stays outside `.github/`.
 * @nullable
 */
export type PatchedUpdateRepoRequestInputApiBaselineFilePaths = { [key: string]: string } | null

export interface PatchedUpdateRepoRequestInputApi {
    /**
     * Baseline file path per run type, with `default` for the rest. Each path is relative to the repo root, ends in `.yml` or `.yaml`, and stays outside `.github/`.
     * @nullable
     */
    baseline_file_paths?: PatchedUpdateRepoRequestInputApiBaselineFilePaths
    /**
     * Post a pull request comment when a run finds visual changes to review.
     * @nullable
     */
    enable_pr_comments?: boolean | null
    /**
     * Post the visual review debt digest to the Slack channels of the teams that own the snapshots. Off by default. The digest goes out every Monday morning.
     * @nullable
     */
    debt_digest_enabled?: boolean | null
    /** Quarantine a snapshot that full runs on the default branch or in the merge queue prove flaky, and lift a quarantine once the last 500 default-branch runs render the snapshot unchanged. `off` (the default) does nothing. `preview` logs each finding and changes nothing. `on` quarantines the snapshot for 14 days and notifies the owning team, and lifts clean quarantines.
     *
     * * `off` - off
     * * `preview` - preview
     * * `on` - on */
    auto_quarantine_mode?: AutoQuarantineModeEnumApi | null
}

export interface UserBasicInfoApi {
    id: number
    first_name: string
    email: string
}

export interface QuarantineSourceRunApi {
    id: string
    branch: string
    commit_sha: string
    created_at: string
    /** @nullable */
    pr_number?: number | null
}

export interface BaselineQuarantineSummaryApi {
    created_by?: UserBasicInfoApi | null
    source_run?: QuarantineSourceRunApi | null
    id: string
    reason: string
    source: string
    /** @nullable */
    expires_at: string | null
    created_at: string
}

export interface BaselineEntryApi {
    /** Active quarantine details when `is_quarantined` is true. Null otherwise. */
    quarantine?: BaselineQuarantineSummaryApi | null
    /** Accepted variants still recorded against this baseline's current hash. Unlike the 30-day and 90-day counts, this has no time window: an accepted variant keeps matching without a new record. A baseline change resets it to zero. */
    active_variants_current_baseline: number
    identifier: string
    run_type: string
    /** @nullable */
    browser: string | null
    /** @nullable */
    thumbnail_hash: string | null
    /** @nullable */
    width: number | null
    /** @nullable */
    height: number | null
    tolerate_count_30d: number
    tolerate_count_90d: number
    is_quarantined: boolean
    last_run_at: string
    baseline_change_count: number
    /** @nullable */
    recent_drift_avg: number | null
}

export type BaselineTotalsApiByRunType = { [key: string]: number }

export interface BaselineTotalsApi {
    by_run_type: BaselineTotalsApiByRunType
    /** Baselines carrying three or more accepted variants of their current hash. */
    variant_pileups: number
    all_snapshots: number
    recently_tolerated: number
    frequently_tolerated: number
    currently_quarantined: number
}

export interface BaselineOverviewApi {
    entries: BaselineEntryApi[]
    totals: BaselineTotalsApi
    truncated: boolean
    generated_at: string
}

/**
 * * `broken` - broken
 * * `unstable` - unstable
 * * `at_risk` - at_risk
 * * `clean` - clean
 */
export type FlakinessStateEnumApi = (typeof FlakinessStateEnumApi)[keyof typeof FlakinessStateEnumApi]

export const FlakinessStateEnumApi = {
    Broken: 'broken',
    Unstable: 'unstable',
    AtRisk: 'at_risk',
    Clean: 'clean',
} as const

export interface FlakinessEntryApi {
    /** Distinct alternate hashes the classifier can still match for this snapshot's current baseline. Reads as how many different images this snapshot is currently allowed to produce. Resets when the baseline moves, because tolerations recorded against an old baseline hash can never match again. */
    variant_count: number
    /** Default-branch runs in the last 7 days where this snapshot failed the gate, so somebody could not merge until it was resolved. Counts every result that is not `unchanged`: a diff over a threshold, a baseline that was never committed or was dropped, and a baseline whose story no longer renders. */
    hard_count: number
    /** Default-branch runs in the last 7 days where this snapshot rendered differently from its baseline and a toleration absorbed it, blocking nobody. */
    soft_count: number
    /** Completed default-branch runs of this run type in the last 7 days. The rate denominator, so a reader can tell 2 failures out of 3 runs from 2 out of 300. */
    window_runs: number
    /** `hard_count` over `window_runs`. The denominator counts every run of this run type, so a snapshot that only started rendering partway through the window reads lower than it is. */
    hard_rate: number
    /** `soft_count` over `window_runs`. */
    soft_rate: number
    /**
     * Last default-branch run in the last 30 days that rendered this snapshot differently from its baseline, whether the gate failed or a toleration absorbed it. Reads over the full window rather than the rate span, so a snapshot that stopped failing still reports when it last did. Null when nothing happened at all.
     * @nullable
     */
    last_flaked_at?: string | null
    /**
     * Mean fraction of pixels that differed across the live variants. Separates sub-pixel noise from a small but real rendering change.
     * @nullable
     */
    avg_diff_percentage?: number | null
    /**
     * Largest pixel diff any absorbed run in the last 30 days produced. Reads the full window rather than the rate span, because it asks for the worst case a snapshot can produce and more days are better evidence of that. Null when nothing was absorbed.
     * @nullable
     */
    worst_soft_diff_percentage?: number | null
    /**
     * Fraction of the 2.5% pixel threshold that `worst_soft_diff_percentage` leaves free. A snapshot is absorbed only while it stays under the threshold, so this is what says whether it will keep doing so: 1.0 means it rendered identically every time it was absorbed, 0.0 means it reached the line and only luck kept it on the passing side. Null when nothing was absorbed, which is not the same as full headroom.
     * @nullable
     */
    headroom?: number | null
    /**
     * Days since the first default-branch run that compared against the current baseline, which is when that baseline took effect. Reads too new for a `broken` snapshot, which records a change against an unmoved baseline on every run.
     * @nullable
     */
    baseline_age_days?: number | null
    /** Gate-failing runs per day over the last 30 days, oldest first. Always that length, so a fixed time axis can be rendered. */
    daily_hard_counts: number[]
    /** Absorbed runs per day over the same 30 days, oldest first. */
    daily_soft_counts: number[]
    /**
     * Index into the daily series where the baseline moved. Null when it moved before the window opened, which is the common case.
     * @nullable
     */
    baseline_moved_day_index?: number | null
    /** An urgency ladder, where each rung asks for a different fix. `broken` fails nearly every run, so its baseline is wrong and quarantining it only hides that. `unstable` fails some runs and not others, the classic flake. `at_risk` never fails, but its worst absorbed diff is already touching the threshold, so the next unrelated change turns it red. `clean` has no gate failure inside the rate span, and any diff it absorbed sits far below the threshold.
     *
     * * `broken` - broken
     * * `unstable` - unstable
     * * `at_risk` - at_risk
     * * `clean` - clean */
    flakiness_state: FlakinessStateEnumApi
    /** True when an active quarantine has run out, is about to, or covers a snapshot that has stopped failing the gate. All three mean a human has to extend it or lift it. */
    needs_decision: boolean
    /** Active quarantine details when `is_quarantined` is true. Null otherwise. */
    quarantine?: BaselineQuarantineSummaryApi | null
    /**
     * Slug of the team that owns the file this snapshot's story lives in, from the repository's ownership files. `unowned` when no entry covers the file. Null when ownership is unknown: the snapshot is not a Storybook snapshot, the newest default-branch run sent no story index, the story is not in it, or the ownership files could not be read.
     * @nullable
     */
    owner_team?: string | null
    identifier: string
    run_type: string
    /** @nullable */
    browser: string | null
    /** @nullable */
    thumbnail_hash: string | null
    /** @nullable */
    width: number | null
    /** @nullable */
    height: number | null
    is_quarantined: boolean
}

/**
 * Listed identifiers per run type, so one suite's noise can be told from another's.
 */
export type FlakinessTotalsApiByRunType = { [key: string]: number }

export interface FlakinessTotalsApi {
    /** Identifiers with an entry in `entries`. */
    listed: number
    /** Identifiers with a current baseline, listed or not. The denominator that says how much of the repo renders consistently. */
    tracked: number
    /** Identifiers whose `flakiness_state` is `broken`. */
    broken: number
    /** Identifiers whose `flakiness_state` is `unstable`. */
    unstable: number
    /** Identifiers whose `flakiness_state` is `at_risk`. */
    at_risk: number
    /** Identifiers whose `flakiness_state` is `clean`. They are listed because they carry a quarantine or older gate failures, and reported here so every listed entry is reachable. */
    clean: number
    /** Listed identifiers per run type, so one suite's noise can be told from another's. */
    by_run_type: FlakinessTotalsApiByRunType
    quarantined: number
    needs_decision: number
}

export interface FlakinessOverviewApi {
    entries: FlakinessEntryApi[]
    totals: FlakinessTotalsApi
    truncated: boolean
    generated_at: string
}

export interface QuarantinedIdentifierEntryApi {
    created_by?: UserBasicInfoApi | null
    /** Run whose failing snapshot prompted this quarantine. Null when quarantine was created without run context. */
    source_run?: QuarantineSourceRunApi | null
    /** Why visual review lifted this quarantine by itself, for example after 500 clean default-branch runs. Empty when a person, an agent, a merged fix, or the expiry ended it, and while it is active. */
    readonly lift_reason: string
    id: string
    identifier: string
    run_type: string
    reason: string
    source: string
    /** @nullable */
    expires_at: string | null
    created_at: string
    updated_at: string
}

export interface PaginatedQuarantinedIdentifierEntryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: QuarantinedIdentifierEntryApi[]
}

export interface QuarantineInputApi {
    /**
     * Snapshot identifier to quarantine.
     * @maxLength 512
     */
    identifier: string
    /**
     * Why this snapshot is being quarantined.
     * @maxLength 255
     */
    reason: string
    /**
     * When the quarantine lifts itself, as an ISO 8601 datetime. Through MCP an omitted or later expiry becomes 30 days from now; anywhere else omitting it means no expiry.
     * @nullable
     */
    expires_at?: string | null
    /**
     * Optional pointer to the run whose failing snapshot prompted this quarantine — used to surface a 'view the failing run' link later.
     * @nullable
     */
    source_run_id?: string | null
    /** Post the quarantine to the Slack channel of the team that owns the story, naming the user who quarantined it. Only Storybook snapshots have an owning team. Best effort: skipped when the story has no owning team or the project has no Slack integration. */
    notify_owners?: boolean
}

export interface UnquarantineQueryApi {
    /**
     * Snapshot identifier to unquarantine
     * @maxLength 512
     */
    identifier: string
}

export interface TolerationPileupEntryApi {
    /** Snapshot identifier, for example a Storybook story id plus theme. */
    identifier: string
    /** Run type the snapshot belongs to, for example `storybook`. */
    run_type: string
    /** Tolerations a person or agent recorded for this snapshot in the window, across every baseline. Each one accepted a different exact rendering, so a high count means the snapshot renders differently from run to run. */
    intentional_count: number
    /** Automatic tolerations in the window: renderings that came in under both diff thresholds. */
    automatic_count: number
    /** Whether an active quarantine already covers this snapshot, so it no longer blocks pull requests. */
    is_quarantined: boolean
}

export interface TolerationPileupsApi {
    /** Matching snapshots, most manual tolerations first. */
    entries: TolerationPileupEntryApi[]
    /** Length of the counting window in days that was applied. */
    window_days: number
    /** Manual toleration threshold that was applied. */
    min_tolerations: number
    /**
     * Automatic toleration threshold that was applied, or null when none was.
     * @nullable
     */
    min_automatic_tolerations: number | null
    /** How many snapshots matched before `limit` was applied. */
    total: number
    /** True when `limit` cut the list short. */
    truncated: boolean
    /** When the list was computed. */
    generated_at: string
}

export interface RunProgressApi {
    /** Changed, new and removed snapshots that gate the run, plus rejected quarantined ones. */
    total: number
    /** Accepted, on this run or on an earlier run of the pull request. */
    approved: number
    /** Accepted on an earlier commit of the pull request, and still counting because the pictures match. */
    approved_on_earlier_commits: number
    /** Accepted by an agent through MCP. */
    approved_via_mcp: number
    /** Rejected. Each one blocks finalize. */
    rejected: number
    /** Not accepted, rejected or tolerated yet. Includes removed snapshots nobody decided on, which finalize accepts by itself. */
    needs_review: number
    /** Tolerated as rendering noise. */
    tolerated: number
}

export interface HeadRunApi {
    /** UUID of the run of the pull request whose verdict gates it. */
    id: string
    /** The commit of that run. */
    commit_sha: string
    /** The run's processing status. */
    status: string
    /** Whether that run is finalized. */
    approved: boolean
}

/**
 * * `review` - review
 * * `observe` - observe
 */
export type RunPurposeEnumApi = (typeof RunPurposeEnumApi)[keyof typeof RunPurposeEnumApi]

export const RunPurposeEnumApi = {
    Review: 'review',
    Observe: 'observe',
} as const

export type SearchMatchTypeEnumApi = (typeof SearchMatchTypeEnumApi)[keyof typeof SearchMatchTypeEnumApi]

export const SearchMatchTypeEnumApi = {
    Exact: 'exact',
    Similar: 'similar',
} as const

/**
 * * `ci_job` - ci_job
 * * `commit_status` - commit_status
 */
export type RunGateEnumApi = (typeof RunGateEnumApi)[keyof typeof RunGateEnumApi]

export const RunGateEnumApi = {
    CiJob: 'ci_job',
    CommitStatus: 'commit_status',
} as const

export interface RunSummaryApi {
    total: number
    changed: number
    new: number
    removed: number
    unchanged: number
    unresolved?: number
    tolerated_matched?: number
}

export type RunApiMetadata = { [key: string]: unknown }

export interface RunApi {
    approved_by?: UserBasicInfoApi | null
    /** How far the review of this run got. Only on the single-run read, null in lists. */
    progress?: RunProgressApi | null
    /** The newest run of the pull request, which finalize needs. Only on the single-run read, null in lists. */
    head_run?: HeadRunApi | null
    /** Whether a finalize without `approve_all` would pass now: this is the pull request's newest run, it is not finalized, nothing is rejected, and every changed and new snapshot is accepted, tolerated or quarantined. A removed snapshot nobody decided on does not hold it back, because finalize accepts it. Only on the single-run read, false in lists. */
    can_finalize?: boolean
    /** Why CI submitted the run. `review` runs gate the PR and need approval. `observe` runs are tracking-only, for example default-branch pushes and merge-queue runs, and can never be approved.
     *
     * * `review` - review
     * * `observe` - observe */
    readonly purpose: RunPurposeEnumApi
    /** How this row matched the `search` query parameter: `exact` (the term is a case-insensitive substring of branch/run type, a commit SHA prefix, or an exact PR number) or `similar` (a fuzzy trigram match, returned only when no exact match exists). Null when the list is not filtered by `search`.
     *
     * * `exact` - exact
     * * `similar` - similar */
    readonly search_match_type: SearchMatchTypeEnumApi | null
    /** What gates the merge for this run, fixed when the run is created. `ci_job`: the CI job that completes the run fails while snapshots are unresolved. `commit_status`: the commit status Visual Review posts is the required check, and the CI job passes on unresolved snapshots.
     *
     * * `ci_job` - ci_job
     * * `commit_status` - commit_status */
    readonly gate: RunGateEnumApi
    /** How many open approvals this run rests on have a baseline that changed after the approval, because another pull request merged a different picture for the same snapshot. A run that would pass gets a failing commit status while this is above 0. Update the branch and review the new run. Only for current `commit_status` pull request runs, and only on the single-run read: 0 elsewhere and in lists. */
    readonly stale_approval_count: number
    /** The identifiers of the snapshots counted in `stale_approval_count`, sorted. Empty wherever `stale_approval_count` is 0. */
    readonly stale_approval_identifiers: readonly string[]
    /** Whether a finalize leaves the run red because of stale approvals. False when finalizing replaces each of them, which happens when another merge landed the same picture this run shows for the snapshot. When true, update the branch and review the new run instead. */
    readonly stale_approvals_block_finalize: boolean
    id: string
    repo_id: string
    status: string
    run_type: string
    commit_sha: string
    branch: string
    /** @nullable */
    pr_number: number | null
    approved: boolean
    /** @nullable */
    approved_at: string | null
    summary: RunSummaryApi
    /** @nullable */
    error_message: string | null
    created_at: string
    /** @nullable */
    completed_at: string | null
    is_stale?: boolean
    /** @nullable */
    superseded_by_id?: string | null
    metadata?: RunApiMetadata
}

export interface PaginatedRunListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: RunApi[]
}

export interface ReviewStateCountsApi {
    needs_review: number
    clean: number
    processing: number
    stale: number
}

export interface ArtifactApi {
    id: string
    content_hash: string
    /** @nullable */
    width: number | null
    /** @nullable */
    height: number | null
    /** @nullable */
    download_url: string | null
}

/**
 * * `inserted` - inserted
 * * `deleted` - deleted
 */
export type ShiftBandKindEnumApi = (typeof ShiftBandKindEnumApi)[keyof typeof ShiftBandKindEnumApi]

export const ShiftBandKindEnumApi = {
    Inserted: 'inserted',
    Deleted: 'deleted',
} as const

export interface ShiftBandApi {
    /** First row of the band, in current-image coordinates. */
    y: number
    /** How many rows the band covers. */
    rows: number
    /** 'inserted' when the current image gained these rows, 'deleted' when it lost them. A deleted band has no rows of its own in the current image, so its y is the seam the removed rows left behind.
     *
     * * `inserted` - inserted
     * * `deleted` - deleted */
    kind: ShiftBandKindEnumApi
}

export interface RowShiftApi {
    /** Where the shift happened, in current-image coordinates. */
    bands: ShiftBandApi[]
    /** Rows the current image gained. */
    inserted_rows: number
    /** Rows the current image lost. */
    deleted_rows: number
    /** Percentage of pixels that differ inside the rows present in both images, 0 to 100. Excludes the shift itself. The stored diff_percentage adds the area of the rows the shift added or removed, and that combined number is what the pixel threshold judges. */
    residual_percentage: number
    /** Percentage of pixels that differ without alignment, which is what the shift would have cost. */
    raw_diff_percentage: number
}

export interface SnapshotHistoryEntryApi {
    current_artifact?: ArtifactApi | null
    row_shift?: RowShiftApi | null
    run_id: string
    snapshot_id: string
    result: string
    branch: string
    commit_sha: string
    created_at: string
    /** @nullable */
    pr_number?: number | null
    /** @nullable */
    diff_percentage?: number | null
    review_state?: string
    /** @nullable */
    ssim_score?: number | null
    change_kind?: string
    size_mismatch?: boolean
}

export interface PaginatedSnapshotHistoryEntryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SnapshotHistoryEntryApi[]
}

export type CreateRunInputApiBaselineHashes = { [key: string]: string }

export type CreateRunInputApiMetadata = { [key: string]: unknown }

export type SnapshotManifestItemApiMetadata = { [key: string]: unknown }

export interface SnapshotManifestItemApi {
    identifier: string
    content_hash: string
    /** @nullable */
    width?: number | null
    /** @nullable */
    height?: number | null
    metadata?: SnapshotManifestItemApiMetadata
}

export interface CreateRunInputApi {
    repo_id: string
    run_type: string
    commit_sha: string
    branch: string
    snapshots: SnapshotManifestItemApi[]
    /** @nullable */
    pr_number?: number | null
    baseline_hashes?: CreateRunInputApiBaselineHashes
    unchanged_count?: number
    removed_identifiers?: string[]
    purpose?: string
    metadata?: CreateRunInputApiMetadata
    is_partial?: boolean
}

export type UploadTargetApiFields = { [key: string]: string }

export interface UploadTargetApi {
    content_hash: string
    url: string
    fields: UploadTargetApiFields
}

export interface CreateRunResultApi {
    run_id: string
    uploads: UploadTargetApi[]
}

export type AddSnapshotsInputApiBaselineHashes = { [key: string]: string }

export interface AddSnapshotsInputApi {
    snapshots: SnapshotManifestItemApi[]
    baseline_hashes?: AddSnapshotsInputApiBaselineHashes
    /** SHA-256 of the story-to-file map the CLI built from the Storybook index.json of this run's build. Every shard of a run sends the same value. Empty when the run sends no map. */
    story_index_hash?: string
}

export interface AddSnapshotsResultApi {
    /** Where to upload the story-to-file map, as a presigned POST with a JSON body. Null when the request sent no map, or the store already holds a map with that hash. */
    story_index_upload?: UploadTargetApi | null
    added: number
    uploads: UploadTargetApi[]
}

export interface ApproveSnapshotInputApi {
    /**
     * The snapshot identifier, such as a Storybook story id plus theme.
     * @maxLength 512
     */
    identifier: string
    /**
     * The snapshot's `current_artifact.content_hash` on the run you pass as `id`. Null only for a `removed` snapshot, and only in a ledger-mode repo: elsewhere finalize accepts removals by itself.
     * @maxLength 128
     * @nullable
     */
    new_hash?: string | null
    /**
     * Optional: the snapshot's `baseline_artifact.content_hash` on that run, or an empty string for a `new` snapshot. When given, the call is refused if the run compares against another baseline, so the decision lands only on the pair of pictures you looked at.
     * @maxLength 128
     * @nullable
     */
    old_hash?: string | null
}

export interface ApproveRunRequestInputApi {
    /** Snapshots to accept, each with `identifier` and `new_hash`. This only records the decision (the per-snapshot "Accept change" action). It does not change the baseline or pass the gate: the finalize endpoint does that. */
    snapshots: ApproveSnapshotInputApi[]
    /**
     * Optional: the highest decision `seq` you read on these snapshots, or 0 when you read none. The call is refused with 409 `decided_since` when someone decided on one of them after that.
     * @minimum 0
     * @nullable
     */
    expected_seq?: number | null
    /** Accept a snapshot someone else rejected. Only for a person who read the rejection. An agent through MCP can never accept over a rejection. */
    override_rejection?: boolean
}

export interface DecisionResultApi {
    /** The run the call was made on. */
    run: RunApi
    /** The newest run of the pull request. A decision counts there when the pictures are the same. */
    head_run: HeadRunApi
    /** How far the review of the newest run got after this call. */
    progress: RunProgressApi
    /** Identifiers whose newest decision already was the one requested, so nothing was written for them and the first decider stays. */
    already_decided: string[]
}

export interface DecisionRefusalApi {
    /** The refused snapshot. Empty when the whole call was refused. */
    identifier: string
    /** Why it was refused, such as `hash_mismatch` or `decided_by_person`. */
    code: string
    /** What went wrong and what to do next. */
    detail: string
    /**
     * The `seq` of the newest decision on the snapshot, when the refusal is about it.
     * @nullable
     */
    current_seq: number | null
}

export interface DecisionErrorApi {
    /** What went wrong and what to do next. */
    detail: string
    /** A stable code for the error, such as `lift_commit_unknown` or `rate_limited`. */
    code?: string
    /** Every refused snapshot. The call is all or nothing, so nothing was written. */
    snapshots: DecisionRefusalApi[]
}

export interface ClearRunRequestInputApi {
    /**
     * Identifiers of the snapshots whose accept or reject to undo, on the run you pass as `id`.
     * @maxItems 500
     * @items.maxLength 512
     */
    identifiers: string[]
    /**
     * Optional: the highest decision `seq` you read on these snapshots, or 0 when you read none. The call is refused with 409 `decided_since` when someone decided on one of them after that.
     * @minimum 0
     * @nullable
     */
    expected_seq?: number | null
    /** Undo a rejection someone else made. Only for a person who read the rejection. Your own rejection undoes without it. An agent through MCP can never undo another user's rejection. */
    override_rejection?: boolean
}

export interface CompleteRunInputApi {
    /**
     * Numeric GitHub Actions job ID of the CI job that completes the run, from `${{ job.check_run_id }}`. Recompute re-runs this job, so it re-reads the verdict without capturing the snapshots again. Omit it outside GitHub Actions.
     * @maxLength 32
     * @pattern ^\d+$
     */
    check_run_id?: string
}

export interface FinalizeRunRequestInputApi {
    /** Accept every changed and new snapshot that nobody decided on before finalizing. Tolerated and quarantined snapshots are left alone, and a rejected snapshot is never accepted, so it still blocks. Leave false to finalize a run you already reviewed: finalizing fails if any change still needs review. */
    approve_all?: boolean
    /** Whether the server commits the approved baseline to the PR branch and greens the gate (the normal path — leave true). Set false only for tooling that commits the baseline itself: the server skips the commit and returns the signed YAML in `baseline_content` instead. With false, the gate is NOT greened, `metadata.baseline_commit_sha` is absent, and no post-approval PR comment is posted. */
    commit_to_github?: boolean
    /** Whether to embed the before/after snapshot images in the post-approval PR comment. The comment itself is posted when the repo has PR comments enabled and `commit_to_github` is true: it updates the run's review prompt when the run has one, and posts a new comment when it does not. This flag only controls the images. Defaults false — the comment stays a text summary unless the reviewer opts in to attach the snapshots. */
    add_images_to_comment_on_pr?: boolean
}

/**
 * * `web` - Visual Review page
 * * `api` - API key
 * * `mcp` - Agent through MCP
 */
export type DecisionChannelEnumApi = (typeof DecisionChannelEnumApi)[keyof typeof DecisionChannelEnumApi]

export const DecisionChannelEnumApi = {
    Web: 'web',
    Api: 'api',
    Mcp: 'mcp',
} as const

export interface FinalizeApproverApi {
    /** Who accepted. */
    user: UserBasicInfoApi | null
    /** How the decision reached Visual Review: `web` (the Visual Review page), `api` (an API key), or `mcp` (an agent through MCP). `mcp` comes from a marker the client sends, so it is a best effort. An accept from before decisions kept a history shows `web`.
     *
     * * `web` - Visual Review page
     * * `api` - API key
     * * `mcp` - Agent through MCP */
    via: DecisionChannelEnumApi
    /** How many of the run's changes this person accepted this way. */
    count: number
    /** The commits of the pull request the accepts were made on. */
    commit_shas: string[]
}

export interface FinalizeResultApi {
    /** The review of the finalized run. */
    progress?: RunProgressApi | null
    /** Who accepted the run's changes, by person and channel, most accepts first. */
    approvers: FinalizeApproverApi[]
    run: RunApi
    baseline_content: string
}

export interface RejectedSnapshotDetailApi {
    /** Who rejected it. */
    by: UserBasicInfoApi | null
    identifier: string
    reason: string
}

/**
 * Every 409 of finalize. `code` says which one, and only its own fields are present.
 */
export interface FinalizeConflictApi {
    /** What went wrong and what to do next. */
    detail: string
    /** A stable code for the error, such as `lift_commit_unknown` or `rate_limited`. */
    code?: string
    /** With `not_fully_resolved`: every rejected snapshot. It clears with a new picture, the rejecter's undo, or a person's explicit override ("accept anyway"). An agent can never clear it. */
    rejected?: RejectedSnapshotDetailApi[]
    /** With `not_fully_resolved`: every snapshot that still needs a decision. */
    needs_review?: string[]
    /**
     * With `stale_run`: the pull request's newest run, which is the one to finalize, when known.
     * @nullable
     */
    head_run_id?: string | null
    /** With `stale_run`: the commit of that newest run, when known. */
    head_commit_sha?: string
}

export interface LiftOnMergeInputApi {
    /**
     * Identifier of a quarantined snapshot in this run, such as a Storybook story ID. The snapshot's picture is what a default-branch run must render for the quarantine to lift. An unchanged snapshot uses its baseline. A changed or new snapshot must be approved first, because requesting a lift never approves a picture.
     * @maxLength 512
     */
    identifier: string
}

/**
 * * `pending` - pending
 * * `applied` - applied
 * * `cancelled` - cancelled
 * * `superseded` - superseded
 */
export type QuarantineLiftStateEnumApi = (typeof QuarantineLiftStateEnumApi)[keyof typeof QuarantineLiftStateEnumApi]

export const QuarantineLiftStateEnumApi = {
    Pending: 'pending',
    Applied: 'applied',
    Cancelled: 'cancelled',
    Superseded: 'superseded',
} as const

export interface QuarantineLiftEntryApi {
    /** UUID of the lift request. */
    id: string
    /** UUID of the quarantine event this request lifts. A later quarantine of the same snapshot is a different event. */
    quarantine_id: string
    /** Snapshot identifier under quarantine. */
    identifier: string
    /** Run type of the quarantine, for example storybook. */
    run_type: string
    /** Pull request whose merge the lift waits for. */
    pr_number: number
    /** Content hash a default-branch run must render, against a baseline entry with the same hash, for the lift to apply. */
    expected_hash: string
    /** `pending` waits for the merge and a matching default-branch run. `applied` lifted the quarantine. `cancelled` was withdrawn, or the pull request closed without merging into the run's branch. `superseded` means the quarantine ended some other way, or another request lifted it.
     *
     * * `pending` - pending
     * * `applied` - applied
     * * `cancelled` - cancelled
     * * `superseded` - superseded */
    state: QuarantineLiftStateEnumApi
    /** The latest verification outcome, in plain words. */
    detail: string
    /** When the lift was requested. */
    created_at: string
    /** When the request last changed. */
    updated_at: string
    /**
     * When the request left `pending`. Null while it waits.
     * @nullable
     */
    resolved_at?: string | null
    /**
     * Run the lift was requested from. Null after that run is deleted.
     * @nullable
     */
    source_run_id?: string | null
    /** User who requested the lift, or on whose behalf an agent did. */
    requested_by?: UserBasicInfoApi | null
    /**
     * Merge commit of the pull request. Set when the lift applies.
     * @nullable
     */
    merge_commit_sha?: string | null
    /**
     * Commit of the default-branch run that proved the fix and lifted the quarantine. A branch that does not contain it still treats the snapshot as quarantined.
     * @nullable
     */
    lifted_at_sha?: string | null
    /** Who requested the lift: `human` for a person in the UI, `agent` for an agent through MCP. */
    source: string
}

export interface RecomputeResultApi {
    run: RunApi
    counts_changed: boolean
    unresolved: number
    ci_rerun_triggered: boolean
    /** @nullable */
    ci_rerun_error?: string | null
}

export interface RejectSnapshotInputApi {
    /**
     * The snapshot identifier, such as a Storybook story id plus theme.
     * @maxLength 512
     */
    identifier: string
    /**
     * The snapshot's `current_artifact.content_hash` on the run you pass as `id`. Null only for a `removed` snapshot, and only in a ledger-mode repo: elsewhere finalize accepts removals by itself.
     * @maxLength 128
     * @nullable
     */
    new_hash?: string | null
    /**
     * Optional: the snapshot's `baseline_artifact.content_hash` on that run, or an empty string for a `new` snapshot. When given, the call is refused if the run compares against another baseline, so the decision lands only on the pair of pictures you looked at.
     * @maxLength 128
     * @nullable
     */
    old_hash?: string | null
    /**
     * What is wrong with the new picture, so the author can fix it. Shown on the pull request.
     * @minLength 1
     * @maxLength 500
     */
    reason: string
}

export interface RejectRunRequestInputApi {
    /** Snapshots to reject, each with `identifier`, `new_hash` and `reason`. */
    snapshots: RejectSnapshotInputApi[]
    /**
     * Optional: the highest decision `seq` you read on these snapshots, or 0 when you read none. The call is refused with 409 `decided_since` when someone decided on one of them after that.
     * @minimum 0
     * @nullable
     */
    expected_seq?: number | null
}

export interface DiffClusterApi {
    x: number
    y: number
    width: number
    height: number
    pixel_count: number
    centroid_x: number
    centroid_y: number
}

export interface ClusterSummaryApi {
    items: DiffClusterApi[]
    total: number
    truncated: boolean
}

/**
 * * `approved` - approved
 * * `rejected` - rejected
 * * `cleared` - cleared
 */
export type DecisionStateEnumApi = (typeof DecisionStateEnumApi)[keyof typeof DecisionStateEnumApi]

export const DecisionStateEnumApi = {
    Approved: 'approved',
    Rejected: 'rejected',
    Cleared: 'cleared',
} as const

export interface SnapshotDecisionApi {
    /** `approved`: accepted. `rejected`: rejected, which blocks finalize. `cleared`: a decision was undone, so the snapshot needs review again.
     *
     * * `approved` - approved
     * * `rejected` - rejected
     * * `cleared` - cleared */
    state: DecisionStateEnumApi
    /** Who made the decision. */
    by: UserBasicInfoApi | null
    /** How the decision reached Visual Review: `web` (the Visual Review page), `api` (an API key), or `mcp` (an agent through MCP). `mcp` comes from a marker the client sends, so it is a best effort. An accept from before decisions kept a history shows `web`.
     *
     * * `web` - Visual Review page
     * * `api` - API key
     * * `mcp` - Agent through MCP */
    via: DecisionChannelEnumApi
    /** When the decision was made. */
    at: string
    /** Why the snapshot was rejected. Empty for other decisions. */
    reason: string
    /** The run of the pull request the decision was made on. */
    run_id: string
    /** The commit of that run. */
    commit_sha: string
    /** Whether the decision was made on an earlier commit of the pull request and still counts here. */
    from_earlier_commit: boolean
    /** Order of the decision within the pull request. Pass the highest `seq` you read as `expected_seq` when you decide, so a decision made after your read is not replaced unseen. */
    seq: number
}

/**
 * * `before` - before
 * * `after` - after
 * * `both` - both
 */
export type EarlierDecisionChangeEnumApi =
    (typeof EarlierDecisionChangeEnumApi)[keyof typeof EarlierDecisionChangeEnumApi]

export const EarlierDecisionChangeEnumApi = {
    Before: 'before',
    After: 'after',
    Both: 'both',
} as const

export interface EarlierSnapshotDecisionApi {
    /** What the earlier decision was.
     *
     * * `approved` - approved
     * * `rejected` - rejected
     * * `cleared` - cleared */
    state: DecisionStateEnumApi
    /** Who made the earlier decision. */
    by: UserBasicInfoApi | null
    /** How the decision reached Visual Review: `web` (the Visual Review page), `api` (an API key), or `mcp` (an agent through MCP). `mcp` comes from a marker the client sends, so it is a best effort. An accept from before decisions kept a history shows `web`.
     *
     * * `web` - Visual Review page
     * * `api` - API key
     * * `mcp` - Agent through MCP */
    via: DecisionChannelEnumApi
    /** When the earlier decision was made. */
    at: string
    /** Why the earlier picture was rejected. Empty for other decisions. */
    reason: string
    /** The commit the earlier decision was made on. */
    commit_sha: string
    /** Which picture changed since: `before` (the baseline, because the default branch or a pull request below changed it), `after` (the pull request's own picture), or `both`.
     *
     * * `before` - before
     * * `after` - after
     * * `both` - both */
    changed: EarlierDecisionChangeEnumApi
}

export type SnapshotApiMetadata = { [key: string]: unknown }

export interface SnapshotApi {
    current_artifact?: ArtifactApi | null
    baseline_artifact?: ArtifactApi | null
    diff_artifact?: ArtifactApi | null
    reviewed_by?: UserBasicInfoApi | null
    cluster_summary?: ClusterSummaryApi | null
    row_shift?: RowShiftApi | null
    /** Whether a quarantine covered this snapshot when the run was last gated, so its diff did not block the pull request. It keeps that value after the quarantine ends or a new one starts. */
    is_quarantined?: boolean
    /** Where the snapshot stands in review on this run: `pending`, `approved` (accepted), `rejected` or `tolerated`, and empty for an unchanged snapshot. In ledger mode a decision made on another run of the pull request counts here while the pictures are the same. */
    review_state: string
    /** The newest decision on the exact before and after pictures this snapshot shows, on any run of the pull request. Null when nobody decided on this pair. */
    decision?: SnapshotDecisionApi | null
    /** Set only when `decision` is null: the newest decision on another picture of this snapshot, which no longer applies because a picture changed. Judge the new picture like any change. */
    earlier_decision?: EarlierSnapshotDecisionApi | null
    id: string
    run_id: string
    identifier: string
    result: string
    classification_reason: string
    /** @nullable */
    diff_percentage: number | null
    /** @nullable */
    diff_pixel_count: number | null
    /** @nullable */
    reviewed_at: string | null
    approved_hash: string
    /** @nullable */
    tolerated_hash_id?: string | null
    metadata?: SnapshotApiMetadata
    /** @nullable */
    ssim_score?: number | null
    change_kind?: string
    size_mismatch?: boolean
}

export interface PaginatedSnapshotListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: SnapshotApi[]
    /** Count of this run's snapshots that match the other filters and whose identifier is quarantined now. Excluded from results unless include_quarantined=true is passed. This can differ from the run's own counts, which use the quarantines at gating time. */
    quarantined_count?: number
}

export interface MarkToleratedInputApi {
    /** UUID of the changed snapshot to mark as a known tolerated alternate. Future runs that produce the same alternate hash for this identifier will not be flagged as changes. */
    snapshot_id: string
}

export interface ToleratedHashEntryApi {
    id: string
    alternate_hash: string
    baseline_hash: string
    reason: string
    /** @nullable */
    diff_percentage: number | null
    created_at: string
    /** @nullable */
    source_run_id: string | null
}

export interface PaginatedToleratedHashEntryListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ToleratedHashEntryApi[]
}

export interface NoRunNeededInputApi {
    /** ID of the Visual Review repo the commit belongs to. */
    repo_id: string
    /** Run type that needs no run at this commit, for example `storybook`. */
    run_type: string
    /**
     * Full SHA of the commit that gets the passing status.
     * @pattern ^[0-9a-f]{40}$
     */
    commit_sha: string
    /** Branch CI ran on. Only logged. */
    branch: string
    /**
     * Pull request the commit belongs to, if any. Only logged.
     * @nullable
     */
    pr_number?: number | null
}

/**
 * * `posted` - posted
 * * `run_exists` - run_exists
 * * `status_gate_off` - status_gate_off
 */
export type NoRunNeededOutcomeEnumApi = (typeof NoRunNeededOutcomeEnumApi)[keyof typeof NoRunNeededOutcomeEnumApi]

export const NoRunNeededOutcomeEnumApi = {
    Posted: 'posted',
    RunExists: 'run_exists',
    StatusGateOff: 'status_gate_off',
} as const

export interface NoRunNeededResultApi {
    /** `posted`: the passing status was posted. `run_exists`: a run of this commit and run type owns the status, so nothing was posted. `status_gate_off`: the repo does not use the Visual Review commit status as its gate, so the CI job is the check and nothing was posted.
     *
     * * `posted` - posted
     * * `run_exists` - run_exists
     * * `status_gate_off` - status_gate_off */
    outcome: NoRunNeededOutcomeEnumApi
    /** What the report did, in one sentence for the CI log. */
    detail: string
}

export type VisualReviewReposListParams = {
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type VisualReviewReposQuarantineListParams = {
    /**
     * Filter by identifier (returns full history)
     */
    identifier?: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter by run type
     */
    run_type?: string
}

export type VisualReviewReposThumbnailsRetrieveParams = {
    /**
     * Narrow the lookup to one run type. The same identifier under two run types is two different images, so omit this only when the caller shows one run type.
     */
    run_type?: string
}

export type VisualReviewReposTolerationPileupsRetrieveParams = {
    /**
     * Keep snapshots that an active quarantine already covers. They are marked with `is_quarantined`. Set to false to see only piles nobody has acted on yet.
     */
    include_quarantined?: boolean
    /**
     * Maximum number of snapshots to return. `total` and `truncated` say whether more matched.
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Also list a snapshot when it collected at least this many automatic tolerations in the window. An automatic toleration is a rendering under both diff thresholds, so it never blocked anybody; many of them still mean the story is unstable. Omit to ignore automatic tolerations when deciding what to list. With 10, the list matches the Tolerate dialog's quarantine suggestion.
     * @minimum 1
     * @maximum 10000
     */
    min_automatic_tolerations?: number
    /**
     * List a snapshot when a person or agent tolerated it at least this many times in the window. The default, 3, is the weekly debt digest's rule. Lower it to see snapshots that are starting to pile up, raise it to see only the worst ones.
     * @minimum 1
     * @maximum 100
     */
    min_tolerations?: number
    /**
     * Only list snapshots of this run type, for example `storybook` or `playwright`.
     * @minLength 1
     * @maxLength 64
     */
    run_type?: string
    /**
     * How many days back to count tolerations. Defaults to 30.
     * @minimum 1
     * @maximum 90
     */
    window_days?: number
}

export type VisualReviewReposRunsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter by where the run stands in review. `needs_review`: a completed pull request run with changes nobody approved yet. `clean`: no changes, or approved. `processing`: diffs still computing. `stale`: superseded by a newer run while its changes were unapproved.
     */
    review_state?: VisualReviewReposRunsListReviewState
    /**
     * Free-text search over branch, commit SHA, run type, and PR number
     */
    search?: string
}

export type VisualReviewReposRunsListReviewState =
    (typeof VisualReviewReposRunsListReviewState)[keyof typeof VisualReviewReposRunsListReviewState]

export const VisualReviewReposRunsListReviewState = {
    Clean: 'clean',
    NeedsReview: 'needs_review',
    Processing: 'processing',
    Stale: 'stale',
} as const

export type VisualReviewReposSnapshotsListParams = {
    /**
     * Number of results to return per page.
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type VisualReviewRunsListParams = {
    /**
     * Filter by branch name
     */
    branch?: string
    /**
     * Filter by full commit SHA
     */
    commit_sha?: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter by GitHub PR number
     */
    pr_number?: number
    /**
     * Filter by where the run stands in review. `needs_review`: a completed pull request run with changes nobody approved yet. `clean`: no changes, or approved. `processing`: diffs still computing. `stale`: superseded by a newer run while its changes were unapproved.
     */
    review_state?: VisualReviewRunsListReviewState
    /**
     * Free-text search over branch, commit SHA, run type, and PR number
     */
    search?: string
}

export type VisualReviewRunsListReviewState =
    (typeof VisualReviewRunsListReviewState)[keyof typeof VisualReviewRunsListReviewState]

export const VisualReviewRunsListReviewState = {
    Clean: 'clean',
    NeedsReview: 'needs_review',
    Processing: 'processing',
    Stale: 'stale',
} as const

export type VisualReviewRunsSnapshotHistoryListParams = {
    /**
     * Identifier of the snapshot to look up, for example a Storybook story id plus theme. Read it from the `identifier` field of a snapshot in the run. It is a name rather than a UUID, and it is required in addition to the run id in the path.
     */
    identifier: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type VisualReviewRunsSnapshotsListParams = {
    /**
     * Whether to leave out snapshots whose result is `unchanged`. Defaults to false. Pass true to list only the changed, new and removed snapshots, which is what a review needs. A large run holds thousands of unchanged snapshots and few changes.
     */
    exclude_unchanged?: boolean
    /**
     * Whether to include snapshots whose identifier is currently quarantined. Defaults to false: quarantined snapshots are excluded from results and reported in quarantined_count instead, since they are noise when reviewing real changes. This filter uses the quarantines active now. Each snapshot's `is_quarantined` flag holds the state when the run was gated, so for an older run pass true and read the flag.
     */
    include_quarantined?: boolean
    /**
     * Number of results to return per page.
     * @maximum 10000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Whether to list only the snapshots whose identifier is currently quarantined. Defaults to false. When true, `include_quarantined` is ignored and quarantined snapshots are returned. Combine with `exclude_unchanged=false` to find a quarantined story that rendered `unchanged`, which is the snapshot to request a lift on merge for. This uses the quarantines active now, not each snapshot's `is_quarantined` flag, so on an older run it misses stories whose quarantine has ended since.
     */
    quarantined_only?: boolean
    /**
     * Only snapshots in this review state on the run, after decisions made on other runs of the pull request. `pending` with `exclude_unchanged=true` lists what still needs a decision.
     *
     * * `pending` - pending
     * * `approved` - approved
     * * `tolerated` - tolerated
     * * `rejected` - rejected
     * @minLength 1
     */
    review_state?: VisualReviewRunsSnapshotsListReviewState
    /**
     * Return only the snapshot with this id, read from the `id` field of a snapshot in the run. Use it to fetch one snapshot without listing the whole run.
     */
    snapshot_id?: string
}

export type VisualReviewRunsSnapshotsListReviewState =
    (typeof VisualReviewRunsSnapshotsListReviewState)[keyof typeof VisualReviewRunsSnapshotsListReviewState]

export const VisualReviewRunsSnapshotsListReviewState = {
    Pending: 'pending',
    Approved: 'approved',
    Tolerated: 'tolerated',
    Rejected: 'rejected',
} as const

export type VisualReviewRunsToleratedHashesListParams = {
    /**
     * Identifier of the snapshot to look up, for example a Storybook story id plus theme. Read it from the `identifier` field of a snapshot in the run. It is a name rather than a UUID, and it is required in addition to the run id in the path.
     */
    identifier: string
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}
