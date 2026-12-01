"""Contract types for engineering_analytics.

Framework-free frozen dataclasses that define the canonical data model this
product exposes — Author, RepoRef, PullRequest, WorkflowRun — plus the
``pr_lifecycle`` deep-tool return types. No Django imports.

Every surface — the named MCP tools, the DRF read endpoints, and the UI — returns
these typed contracts. The product runs its curated HogQL privately behind them;
nothing is registered as a global view. Where a caveat is load-bearing on a deep
tool it rides as a ``metric_quality`` field (``pr_lifecycle``); the aggregate
endpoints carry their caveats in honest field names (``open_to_merge_seconds``)
and serializer/tool docs.

These use ``pydantic.dataclasses.dataclass`` rather than the stdlib variant: same
``is_dataclass()`` compatibility (so ``DataclassSerializer`` keeps working) but
with runtime validation on construction, so a mapper that hands back the wrong
shape fails at the facade boundary instead of producing malformed JSON later.

Provider-specific shapes (GitHub column names, nesting) never reach here — the
read layer maps them into these types. Reviewers and file paths are
intentionally absent until the warehouse data that backs them lands.
"""

from dataclasses import field
from datetime import date, datetime, timedelta
from typing import Any

from pydantic.dataclasses import dataclass

from posthog.hogql.database.models import FieldOrTable

from posthog.enums import LabeledStrEnum

from products.data_modeling.backend.facade.managed_viewset_hooks import DEFAULT_MANAGED_VIEW_SYNC_FREQUENCY


class CIEngine(LabeledStrEnum):
    GITHUB_ACTIONS = "github_actions", "GitHub Actions"
    DEPOT_CI = "depot_ci", "Depot CI"


class QueryWorkLimitExceededError(Exception):
    """The complete result needs more warehouse queries than one request allows."""


class GitHubSourceNotConnectedError(Exception):
    """Raised when a team has no GitHub warehouse source — the curated queries
    reference ``github_*`` tables that aren't in the catalog. Surfaces as a clear
    4xx so the UI prompts to connect a source and an agent gets an actionable
    error instead of a misleading empty result. Framework-free; the presentation
    layer translates it to an HTTP response.
    """

    DEFAULT_MESSAGE = "Connect a GitHub data warehouse source to use engineering analytics."

    def __init__(self, message: str = DEFAULT_MESSAGE) -> None:
        super().__init__(message)


# The product's rollout flag: gates the API surface (PostHogFeatureFlagPermission) and the CI-signals sweep.
ENGINEERING_ANALYTICS_FEATURE_FLAG = "engineering-analytics"
# Evaluated per organization, not per person: the view sync runs with no user, and a materialized view
# spends the team's warehouse compute, so no team gets one without opting in.
MATERIALIZED_VIEWS_FEATURE_FLAG = "engineering-analytics-friction"


# The default labels would equal the choices of data_warehouse's backfill lifecycle state. Two classes with
# identical choices get no class-derived OpenAPI name, so these labels must stay distinct.
class CISignalsSyncStatus(LabeledStrEnum):
    RUNNING = "running", "Sync Running"
    COMPLETED = "completed", "Sync Completed"
    FAILED = "failed", "Sync Failed"


@dataclass(frozen=True)
class CISignalsConfig:
    configured: bool
    enabled: bool
    sync_status: CISignalsSyncStatus | None


class QuarantineWriteError(Exception):
    """A quarantine write could not be completed — no GitHub App installed on the
    target repo, the App lives on a different org, a malformed quarantine file, or a
    failed GitHub call. Carries a message safe to show the user verbatim. Framework-free;
    the presentation layer maps it to a 400 so the UI explains what to fix.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class UnknownDoraEnvironmentError(Exception):
    """A DORA read named deploy environments the source did not deploy to in the scan window.
    Framework-free; the presentation layer maps it to a 400 on the ``environment`` parameter.
    """

    def __init__(self, environments: list[str]) -> None:
        super().__init__(f"Unknown deploy environments: {', '.join(environments)}")
        self.environments = environments


class PRState(LabeledStrEnum):
    OPEN = "open"
    CLOSED = "closed"
    MERGED = "merged"


class WorkflowConclusion(LabeledStrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    TIMED_OUT = "timed_out"
    NEUTRAL = "neutral"


class MetricQuality(LabeledStrEnum):
    """How much to trust a metric, surfaced on a deep-tool return so an
    autonomous caller can act on the result without paraphrasing a caveat.

    - ``precise``: computed directly from the data, no known approximation.
    - ``coarse``: a usable approximation with a known systematic gap (e.g. the
      read layer's ``open_to_merge_seconds`` combines draft and ready-for-review
      time).
    - ``partial``: real but incomplete, because backing data hasn't landed yet
      (e.g. ``pr_lifecycle`` has no review/comment events).
    """

    PRECISE = "precise"
    COARSE = "coarse"
    PARTIAL = "partial"


class WorkflowHealthRunScope(LabeledStrEnum):
    """Which population of runs a workflow surface reports on.

    - ``all``: every run in the window.
    - ``default_branch``: runs whose head branch is master or main.
    - ``pull_request``: runs on a non-default branch that carry PR attribution and are not
      merge-queue gate runs.
    - ``merge_queue``: gate runs the merge queue fired before a merge landed.

    The three narrow values never overlap, so a caller can compare them without double-counting.
    They do not cover ``all``: a run on a non-default branch with no PR attribution (a fork PR,
    a release branch) appears only under ``all``, because GitHub does not associate a fork PR
    with its runs.
    """

    ALL = "all"
    DEFAULT_BRANCH = "default_branch"
    PULL_REQUEST = "pull_request"
    MERGE_QUEUE = "merge_queue"


class BrokenTestState(LabeledStrEnum):
    """How a live CI-failure fingerprint is behaving right now — the broken-tests classifier's
    verdict, ordered by triage urgency (``breaking_master`` on top, ``pr_only`` last). Inferred
    from the failure fingerprints and the latest default-branch job status; see
    ``logic/queries/broken_tests.py`` for the thresholds.

    - ``breaking_master``: has failed on the default branch and that job's latest completed run
      is still red — trunk is broken by this right now.
    - ``blocking_merge_queue``: failed on a merge-queue gate branch and never on the default
      branch — it stopped a merge on a commit that had already passed the PR's own CI, which is
      the semantic-conflict class a merge queue exists to catch. Trunk is still green, so this
      ranks below ``breaking_master``, but it is holding up landings right now.
    - ``novel_burst``: first seen within the last day and already spreading across several PR
      branches, not on the default branch yet — a new failure catching on.
    - ``potentially_resolved``: hit the default branch but that job's latest run is green again —
      probably already fixed.
    - ``flaky``: sporadic across two or more branches over more than a day, never on the default
      branch — a recurring flake, not a trunk break.
    - ``pr_only``: confined to a single branch — one PR's own problem, the lowest signal.
    """

    BREAKING_MASTER = "breaking_master"
    BLOCKING_MERGE_QUEUE = "blocking_merge_queue"
    NOVEL_BURST = "novel_burst"
    POTENTIALLY_RESOLVED = "potentially_resolved"
    FLAKY = "flaky"
    PR_ONLY = "pr_only", "PR Only"


class PRLifecycleEventKind(LabeledStrEnum):
    OPENED = "opened"
    READY_FOR_REVIEW = "ready_for_review"
    CONVERTED_TO_DRAFT = "converted_to_draft"
    CI_STARTED = "ci_started", "CI Started"
    CI_FINISHED = "ci_finished", "CI Finished"
    MERGED = "merged"
    CLOSED = "closed"


class QuarantineMode(LabeledStrEnum):
    # "run": the test still executes but cannot fail the suite. "skip": not run at all.
    RUN = "run"
    SKIP = "skip"


class CITestRunner(LabeledStrEnum):
    PYTEST = "pytest"
    JEST = "jest"


class QuarantineRunner(LabeledStrEnum):
    PYTEST = "pytest"
    JEST = "jest"
    PLAYWRIGHT = "playwright"


class QuarantineLifecycle(LabeledStrEnum):
    """Where an entry sits relative to its expiry: ``active`` (more than 7 days
    left), ``expiring_soon`` (7 days or fewer left), ``in_grace`` (expired up to
    7 days ago — inert, but its removal is not yet mandatory), ``overdue``
    (expired beyond the 7-day grace period).
    """

    ACTIVE = "active"
    EXPIRING_SOON = "expiring_soon"
    IN_GRACE = "in_grace"
    OVERDUE = "overdue"


class QuarantineSelectorKind(LabeledStrEnum):
    PRODUCT = "product"
    FILE = "file"
    DIRECTORY = "directory"
    TEST = "test"


class QuarantineRequestAction(LabeledStrEnum):
    """What a write to the quarantine file does. ``quarantine`` adds (or replaces) an
    entry and files a fresh tracking issue; ``extend`` re-stamps an existing entry's
    expiry, reusing its issue; ``remove`` deletes the entry. All three open a PR.
    """

    QUARANTINE = "quarantine"
    EXTEND = "extend"
    REMOVE = "remove"


@dataclass(frozen=True)
class GitHubSource:
    """A selectable ``(source, repo)`` the team can analyze — one entry per repository a source is
    configured to sync, so a source syncing several repositories appears once per repo. A caller
    passes ``id`` back as ``source_id`` and ``repo`` back as ``repo`` to read that specific repo;
    ``prefix`` is a display label so a picker can tell two entries of the same source apart.
    """

    id: str
    # Configured repository as 'owner/name' (from the source's job inputs), or '' if unknown.
    repo: str
    # User-chosen warehouse table-name prefix for this source, or '' when none was set.
    prefix: str
    # True when this repo has both pull_requests and workflow_runs synced (what the resolver needs to
    # read it). The default (unscoped) page should select the first synced entry, so its label matches
    # the repo the backend actually resolves — a still-backfilling repo listed first must not mislabel it.
    synced: bool = False


@dataclass(frozen=True)
class GitHubTeamMembership:
    """One person's membership of one GitHub org team, read from the synced roster snapshot."""

    # The member's GitHub login, lowercased so a reader can match it against a stored identity.
    member_handle: str
    team_slug: str
    team_name: str
    # False whenever the snapshot cannot say otherwise: GitHub omits the role column on some syncs.
    is_maintainer: bool


@dataclass(frozen=True)
class DepotCIRepoUsage:
    repo: str
    elapsed_seconds: float
    estimated_cost_usd: float


@dataclass(frozen=True)
class GitHubTeamRoster:
    """Every synced org team membership, and whether there was a snapshot to read at all.

    ``synced`` is false when no connected source carries the membership endpoint. It is off by
    default and needs the org Members grant, so a caller must be able to say "the roster isn't
    synced here" rather than read an empty result as "that team has nobody on it". The snapshot is
    also only as fresh as the source's last sync, so it can lag the live team.
    """

    memberships: tuple[GitHubTeamMembership, ...]
    synced: bool


@dataclass(frozen=True)
class ExpectedWarehouseView:
    """A code-generated warehouse view this product exposes as a team-scoped DataWarehouse saved
    query. data_modeling adapts it into its own ``ExpectedView`` without importing this product's
    internals (avoids a dependency cycle). ``query`` is the HogQL SELECT body; ``fields`` maps column
    name -> a ``FieldOrTable`` instance, from which data_modeling derives the stored
    ``{"hogql": <field class>, "clickhouse": <type>, "valid": True}`` metadata via its shared
    ``_get_columns_from_fields`` path (the same one revenue analytics uses) — so the type strings are
    never hand-written here and can't drift from the real field classes.
    """

    name: str
    query: str
    fields: dict[str, FieldOrTable]
    materialized: bool = False
    sync_frequency: timedelta = DEFAULT_MANAGED_VIEW_SYNC_FREQUENCY
    incremental_config: dict[str, Any] | None = None


@dataclass(frozen=True)
class RepoRef:
    provider: str
    owner: str
    name: str


@dataclass(frozen=True)
class Author:
    handle: str
    display_name: str
    avatar_url: str
    is_bot: bool


@dataclass(frozen=True)
class PullRequest:
    id: int
    number: int
    title: str
    author: Author
    repo: RepoRef
    state: PRState
    is_draft: bool
    created_at: datetime
    merged_at: datetime | None
    closed_at: datetime | None


@dataclass(frozen=True)
class MergedPullRequest:
    """A merged pull request reduced to its branch-tip head SHA — the discovery seam for ReviewHog
    telemetry ("which PRs merged recently, and the commit at each branch tip"). ``head_sha`` is the
    run / branch-tip SHA (``head.sha``), never the ephemeral ``refs/pull/N/merge`` commit (SPEC §7).
    ``merged_at`` and ``head_sha`` are non-null and non-empty by construction: the read keeps only
    PRs that actually merged and whose snapshot carries a branch-tip SHA (a malformed row without
    one is excluded, not surfaced as an empty SHA no consumer could use).
    """

    number: int
    head_sha: str
    merged_at: datetime


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    workflow_name: str
    head_sha: str
    # None while a run is still in progress — it has no conclusion yet.
    conclusion: WorkflowConclusion | None
    run_started_at: datetime
    updated_at: datetime
    # None until the run completes — the curated builder only computes a duration
    # for completed runs (see workflow_runs.build_query).
    duration_seconds: int | None


@dataclass(frozen=True)
class WorkflowRunDetail:
    """A single workflow run, for the run detail page. Run-level only — per-job/step data isn't in
    the warehouse yet (see WORKFLOW_JOBS_COLUMNS). ``pr_number`` is 0 when the run isn't attributed
    to a pull request (fork PR, or a push with no open PR); multi-PR runs credit the first only.
    """

    repo: RepoRef
    id: int
    workflow_name: str
    head_sha: str
    head_branch: str
    # Raw run status: 'queued', 'in_progress', 'completed', ... (passthrough).
    status: str
    # Raw conclusion passthrough ('success' / 'failure' / 'timed_out' / 'cancelled' / 'skipped' /
    # 'action_required' / ...), or None while still in progress. Kept as a str (not WorkflowConclusion)
    # because the data carries conclusions outside that enum.
    conclusion: str | None
    # None for a queued/barely-started run whose timestamp the warehouse hasn't landed yet — the curated
    # builder parses these with the OrNull variant, so a sparse row maps to None rather than failing.
    run_started_at: datetime | None
    updated_at: datetime | None
    # None until the run completes — duration is only computed for completed runs.
    duration_seconds: int | None
    # Re-run attempt number; 1 for the first attempt.
    run_attempt: int
    # Attributed pull request number, or 0 when unattributed.
    pr_number: int
    # The PR whose merge produced this run's head commit: the merged PR whose merge commit is this
    # head SHA, falling back to the commit subject's `(#NNNN)` suffix. None when neither resolves.
    # This is the only PR attribution a default-branch push has, since its `pull_requests`
    # association is empty by then, so consumers read `pr_number` first and fall back to this (SPEC §6).
    commit_pr_number: int | None
    # A merge-queue gate attempt landing `pr_number`. Counts as CI; not as a push the author made.
    is_merge_queue: bool
    ci_engine: CIEngine | None = None
    native_run_id: str | None = None
    native_workflow_run_id: str | None = None
    # GitHub's numeric workflow id, which a rename of the workflow keeps. None for a Depot CI run and
    # for a run whose source table does not carry the id.
    workflow_id: int | None = None
    # The event that triggered the run ('push', 'pull_request', 'schedule', ...). None when unknown.
    event: str | None = None


@dataclass(frozen=True)
class WorkflowRunActivityPoint:
    """A single workflow run reduced to the fields the run-activity chart plots: start time, duration,
    conclusion, branch, and attributed PR. Deliberately leaner than ``WorkflowRunDetail`` so the chart can
    load far more runs across the full window (for the scatter, the in-flight band, and the focus-lens
    brush) than the capped run-detail table, without the per-row wire cost of the full detail shape.
    """

    run_id: int
    # Raw conclusion passthrough ('success' / 'failure' / 'timed_out' / ...), or None while still running.
    conclusion: str | None
    # Always set here (unlike the shared WorkflowRunDetail shape): the windowed query filters on
    # run_started_at, so a run with no parseable start timestamp is excluded — it can't be placed on the
    # chart's time axis anyway. Non-null keeps the contract honest for this chart-only endpoint.
    run_started_at: datetime
    # None until the run completes — duration is only computed for completed runs.
    duration_seconds: int | None
    head_branch: str
    # Attributed pull request number, or 0 when unattributed.
    pr_number: int
    # Head commit SHA — lets a chart point link to the commit (e.g. the repo-health bar → GitHub commit).
    head_sha: str
    ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class WorkflowRunActivity:
    """The run-activity chart's data for one workflow over a window: compact per-run points plus an
    explicit truncation signal. ``points`` is capped at ``limit`` (newest first); ``truncated`` is True
    when more runs matched than the cap, so the chart can label itself as covering only the most recent
    runs rather than the full window. Higher-capped than the run-detail table, so the chart still spans
    multiple days on busy workflows where the smaller table cap would collapse to a sliver.
    """

    points: list[WorkflowRunActivityPoint]
    truncated: bool
    limit: int


@dataclass(frozen=True)
class WorkflowJobStep:
    """One step of a job, in the order the job ran it."""

    number: int
    name: str
    # Raw status / conclusion passthrough; conclusion is None until the step finishes.
    status: str
    conclusion: str | None
    started_at: datetime | None
    completed_at: datetime | None
    duration_seconds: int | None


@dataclass(frozen=True)
class WorkflowJob:
    """One job within a workflow run, for the run's expandable job breakdown. ``estimated_cost_usd``
    is derived from the runner tier (parsed from ``runner_label``) and the job's elapsed time via the
    cost model; None when the tier is unknown or the job hasn't finished.
    """

    id: int
    run_id: int
    name: str
    # Raw status / conclusion passthrough; conclusion is None while the job is still in progress.
    status: str
    conclusion: str | None
    # None while queued / running, respectively.
    started_at: datetime | None
    completed_at: datetime | None
    duration_seconds: int | None
    # Where the job ran: 'github_hosted' (free for open source), 'self_hosted' (billable), or 'unknown'.
    # Provider-neutral so other CI providers can slot in.
    runner_provider: str
    # The job's runner tier label, e.g. '16-core' (self-hosted) or 'ubuntu-latest' (GitHub-hosted).
    runner_label: str
    estimated_cost_usd: float | None
    ci_engine: CIEngine | None = None
    native_run_id: str | None = None
    native_workflow_run_id: str | None = None
    native_job_id: str | None = None
    native_attempt_id: str | None = None
    # Empty when the source reports no steps for the job, as for a Depot CI job.
    steps: list[WorkflowJobStep] = field(default_factory=list)


class JobLogBadgeKind(LabeledStrEnum):
    CACHE = "cache", "Cache"
    MIGRATIONS = "migrations", "Migrations"


class JobLogBadgeState(LabeledStrEnum):
    HIT = "hit", "Cache hit"
    PARTIAL = "partial", "Older cache"
    MISS = "miss", "Cache miss"
    FAILED = "failed", "Cache restore failed"
    NONE = "none", "No migrations"
    APPLIED = "applied", "Migrations applied"


@dataclass(frozen=True)
class JobLogBadge:
    """One thing a job's log says happened, with how often. ``detail`` names each occurrence
    (a cache key, a migration), capped, and may hold fewer entries than ``count``."""

    kind: JobLogBadgeKind
    state: JobLogBadgeState
    count: int
    detail: list[str]


@dataclass(frozen=True)
class JobStepLogBadges:
    number: int
    badges: list[JobLogBadge]


@dataclass(frozen=True)
class JobLogInsights:
    """What one job's log says it did with caches and migrations.

    ``log_read`` is False when there is no log to read: a Depot CI job, an unknown job, or a failed
    fetch. ``attributed_to_steps`` is False when the log's step markers did not match the job's steps,
    and then ``steps`` is empty and ``job`` alone carries the badges. ``log_truncated`` is True when
    only part of the log was parsed, so an outcome in the missing part is not reported.
    """

    log_read: bool
    attributed_to_steps: bool
    job: list[JobLogBadge]
    steps: list[JobStepLogBadges]
    log_truncated: bool = False


@dataclass(frozen=True)
class CIDataFreshness:
    """When the stored CI data was last synced from its source.

    Each time is when the last completed sync of the table started, so every stored row is at least
    that fresh. For a repository that also syncs Depot CI, it is the older of the GitHub and the Depot
    time. None when a table never synced, or when the jobs table is not synced at all.
    """

    runs_synced_at: datetime | None
    jobs_synced_at: datetime | None


# A matrix selection names its jobs one by one, and the largest matrices hold fewer jobs than this.
CI_TIMING_MAX_JOB_IDS = 200


class CITimingKind(LabeledStrEnum):
    WORKFLOW = "workflow", "Workflow"
    MATRIX = "matrix", "Matrix"
    JOB = "job", "Job"
    STEP = "step", "Step"


class CITimingIdentity(LabeledStrEnum):
    WORKFLOW_ID = "workflow_id", "Workflow id"
    WORKFLOW_NAME = "workflow_name", "Workflow name"


class CITimingSampleStatus(LabeledStrEnum):
    SUCCESS = "success", "Success"
    FAILURE = "failure", "Failure"


class CITimingUnavailableReason(LabeledStrEnum):
    DEFAULT_BRANCH_UNKNOWN = "default_branch_unknown", "Default branch unknown"
    JOBS_NOT_SYNCED = "jobs_not_synced", "Jobs not synced"
    NOT_EXECUTED = "not_executed", "Not executed"


@dataclass(frozen=True)
class CITimingSample:
    """One default-branch run that ran the same work as the selection, and how long that work took."""

    run_id: int
    run_attempt: int
    # None for a workflow or matrix selection, which spans several jobs.
    job_id: int | None
    # None unless the selection is a step. Steps match by name, so this can differ from the selected number.
    step_number: int | None
    ci_engine: CIEngine
    native_run_id: str | None
    native_workflow_run_id: str | None
    native_job_id: str | None
    native_attempt_id: str | None
    status: CITimingSampleStatus
    duration_seconds: float
    completed_at: datetime
    head_sha: str


@dataclass(frozen=True)
class CITimingContext:
    """How long a selected workflow, matrix, job or step took on the default branch in the last days.

    ``sample_count`` and ``average_seconds`` cover the successful samples only. ``recent`` holds the
    newest matched samples of any status. No sample is ever taken from a different workflow, job or
    runner, so sparse history reads as a null average and never as a looser comparison.
    """

    default_branch: str | None
    window_days: int
    identity: CITimingIdentity
    runs_scanned: int
    # True when more eligible runs existed in the window than were scanned.
    sampled: bool
    sample_count: int
    average_seconds: float | None
    recent: list[CITimingSample]
    runs_synced_at: datetime | None
    jobs_synced_at: datetime | None
    unavailable_reason: CITimingUnavailableReason | None


@dataclass(frozen=True)
class WorkflowRunnerCost:
    """One runner tier's share of a workflow's CI spend — for the single-workflow "where the spend
    goes" breakdown. ``provider`` is 'self_hosted' (billable) / 'github_hosted' (free) / 'unknown';
    ``runner_label`` is the tier (e.g. '16-core', 'ubuntu-latest'). estimated_cost_usd is None for
    non-billable tiers (github-hosted / non-Linux), which still show their minutes + job count.
    """

    provider: str
    runner_label: str
    job_count: int
    billable_minutes: float
    estimated_cost_usd: float | None


@dataclass(frozen=True)
class WorkflowCost:
    """One workflow's billable CI spend within a scope (a PR, or a window) — same shape as the per-PR
    rollup but keyed by ``workflow_name``, for the per-workflow cost column. Billable runners only.
    """

    workflow_name: str
    billable_minutes: float
    estimated_cost_usd: float | None
    costed_jobs: int
    unsettled_jobs: int
    excluded_jobs: int


@dataclass(frozen=True)
class RunCost:
    """One workflow run's billable CI spend within a PR — the per-run cost shown when a PR's workflow
    row is expanded to its runs. Keyed by ``(ci_engine, run_id, run_attempt)`` so a re-run's attempts stay
    distinct. Billable runners only; same exclusion rules as ``PRCostSummary``.
    """

    run_id: int
    run_attempt: int
    billable_minutes: float
    estimated_cost_usd: float | None
    ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class PRLLMSpend:
    """Agent LLM token spend attributed to one PR, summed over the ``$ai_generation`` events stamped
    with the PR's git branch (``$ai_git_branch``).

    Attribution is by branch, not head SHA: a coding agent stamps the branch at capture time — before
    the PR exists — and the ``github_pull_requests`` snapshot keeps only the latest head, so a SHA join
    would drop every push but the last. Surfaced as ``PRCostSummary.llm_spend``, and None there when no
    generation matched (so the UI hides the row rather than showing a $0 line).
    """

    cost_usd: float
    input_tokens: int
    output_tokens: int
    generations: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    peak_context_tokens: int


@dataclass(frozen=True)
class AuthorPRLLMSpend:
    number: int
    title: str
    state: PRState
    head_branch: str
    created_at: datetime
    llm_spend: PRLLMSpend | None


@dataclass(frozen=True)
class AuthorLLMSpendList:
    items: list[AuthorPRLLMSpend]
    truncated: bool
    limit: int


@dataclass(frozen=True)
class LLMSpendCoverage:
    cost_usd: float
    attributed_cost_usd: float
    generations: int
    attributed_generations: int


@dataclass(frozen=True)
class PRCostSummary:
    """Estimated CI spend for one PR, summed over the jobs of all its workflow runs.

    Billable runners only: provider-hosted runners (free GitHub-hosted minutes) and non-Linux tiers
    carry no honest figure and are counted in ``excluded_jobs`` rather than mis-costed. The dollar
    figure comes from the (currently Depot-shaped) cost model in ``logic.cost``; the contract stays
    provider-neutral so other CI providers can slot in. ``jobs_available`` is False when the optional
    job-level source (``github_workflow_jobs``) isn't synced — every figure is then zero/None and the
    UI hides the cost cards. ``estimated_cost_usd`` is None when nothing was costable, so a PR with
    only unsettled jobs reads as "no figure yet", not ``$0.00``.
    """

    jobs_available: bool
    # Billable CI minutes: each costed (self-hosted) job's elapsed time, summed. Parallel jobs add up, so
    # this is compute time spent, not wall-clock run duration.
    billable_minutes: float
    # Estimated dollar cost (sum of per-job estimates), or None when no job was costable.
    estimated_cost_usd: float | None
    # Costed jobs (billable Linux runner, finished).
    costed_jobs: int
    # Billable Linux jobs still queued/running (no elapsed) — excluded from cost, surfaced as "unsettled".
    unsettled_jobs: int
    # Jobs on provider-hosted (GitHub-hosted, free) or non-Linux runners — outside the estimate.
    excluded_jobs: int
    # Same spend broken down per workflow, so the PR's per-workflow table can show a cost column.
    by_workflow: list[WorkflowCost]
    # Same spend broken down per workflow run, keyed by (ci_engine, run_id, run_attempt), so the expanded runs
    # table under a workflow can show a per-run cost column (rolling up to the per-workflow figure).
    by_run: list[RunCost]
    # Agent LLM token spend attributed to this PR by git branch ($ai_git_branch), or None when no
    # $ai_generation matched — independent of the CI cost figures above, so it can be present even when
    # jobs_available is False (the two spend sources sync separately).
    llm_spend: PRLLMSpend | None = None


@dataclass(frozen=True)
class PRLifecycleEvent:
    kind: PRLifecycleEventKind
    at: datetime
    detail: str | None = None
    # Integer run id for ci_* events. It is unique only together with ci_engine.
    run_id: int | None = None
    ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class PRLifecycle:
    pull_request: PullRequest
    events: list[PRLifecycleEvent]
    metric_quality: MetricQuality = MetricQuality.PARTIAL


@dataclass(frozen=True)
class CIFailureLogLine:
    """One line of a job's failure log. ``original_line`` is the line's 1-based position in the full
    pre-thinning log, or None for a ``... N lines omitted ...`` marker between kept blocks — the gap
    between consecutive ``original_line`` values is how many lines were elided. The number is the only
    durable anchor back to the original, which isn't stored and which GitHub expires.
    """

    original_line: int | None
    text: str


@dataclass(frozen=True)
class CIJobFailureLog:
    """One failed CI job's thinned failure log, as ordered lines. The worker fetches logs for failed
    jobs only, so every job here is a failure. ``lines`` is the thinned failure region (errors plus
    surrounding context, with omission markers) in order; capped per job, with ``truncated`` set when
    the job had more.
    """

    job_id: int
    run_id: int
    # Raw job conclusion passthrough ('failure' / 'timed_out' / ...).
    conclusion: str
    # Git branch the run was triggered on, or '' when unknown.
    branch: str
    # Total lines in the full job log before thinning — the denominator for each line's original_line;
    # 0 when unknown (a record emitted before orig_total stamping).
    original_total_lines: int
    line_count: int
    lines: list[CIFailureLogLine]
    truncated: bool
    ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class CIFailureLogs:
    """Thinned CI failure logs for one pull request, grouped by failed job.

    Attribution follows the locked rule (SPEC §6): the PR is resolved to its workflow runs via the
    ``pull_requests`` association (all pushes, never a head-SHA join that would drop earlier ones),
    then logs are joined by ``run_id``. ``runs_attributed`` is how many runs the PR resolved to;
    ``logs_available`` is False when no failure-log records were found for those runs — CI hasn't
    failed, the logs aged out of the short Logs retention, or (fork PRs) the runs carry no PR
    association to resolve.
    """

    pr_number: int
    repo: RepoRef
    runs_attributed: int
    logs_available: bool
    jobs: list[CIJobFailureLog]
    # True when the overall line cap across all jobs was hit.
    truncated: bool


# The one caveat that governs every flaky figure, defined once here (the canonical-types home)
# so the API/MCP description and any other consumer-facing copy read from it instead of drifting.
FLAKY_TEST_SIGNAL_CAVEAT = (
    "Counts are absolute, never rates: CI emits every failure but omits ordinary passing spans, "
    "so there is no execution denominator. "
    "'suspected_regression' means no recovery was recorded in this data, not that the test never flakes."
)


class FlakyTestClassification(LabeledStrEnum):
    # One commit both failed and passed the test: a re-run attempt going green, or an in-job retry.
    CONFIRMED_FLAKE = "confirmed_flake"
    # Only failures recorded, which is absence of proof, not proof of a regression.
    SUSPECTED_REGRESSION = "suspected_regression"
    # A tolerated failure recorded while the test is masked by quarantine.
    QUARANTINED = "quarantined"

    @classmethod
    def from_run_evidence(
        cls, *, quarantined_failed_run_count: int, same_commit_recovery_run_count: int
    ) -> "FlakyTestClassification":
        # Quarantine wins over a recovery proof: it is already masked, so surface that first.
        if quarantined_failed_run_count > 0:
            return cls.QUARANTINED
        if same_commit_recovery_run_count > 0:
            return cls.CONFIRMED_FLAKE
        return cls.SUSPECTED_REGRESSION


@dataclass(frozen=True)
class FlakyTestItem:
    """One test in the active test-health queue, aggregated from the per-test CI spans in the Traces store.

    Ranked by blast radius: what a failing test costs, not how often it flakes. This queue only
    sees the main pytest and Jest CI suites. Evidence is counted per CI run, never per span or run
    attempt: one run fans a test across matrix legs and re-run attempts re-test the same commit, so
    only the run grain counts one failure once. See ``FLAKY_TEST_SIGNAL_CAVEAT`` for why every figure
    is an absolute count.
    """

    runner: CITestRunner
    # Stable test identity (the span name), runner-specific and not necessarily runnable.
    nodeid: str
    # Runnable selector. Exact when the CI reporter stamped it; best-effort for older pytest spans.
    selector: str
    classification: FlakyTestClassification
    # Runs where one commit both failed and passed the test: a later run attempt going green, or an
    # in-job retry. A pass in a different run is a different commit and proves nothing, hence the name.
    same_commit_recovery_run_count: int
    failed_run_count: int
    # Master/branch failures carry no PR number and don't count here.
    failed_pr_count: int
    # master/main approximation: the source doesn't record the default branch.
    master_failed_run_count: int
    quarantined_failed_run_count: int
    last_signal_at: datetime


@dataclass(frozen=True)
class FlakyTestList:
    """The active test-health queue for a window: tests with a live failure signal, ranked by blast
    radius (trunk first, then PRs, then runs), capped at ``limit`` with an explicit truncation flag
    (same shape as ``PullRequestList``). A test qualifies on any same-commit recovery, any
    default-branch failure, failures on at least ``min_failed_prs`` distinct PRs, or a quarantined failure.
    """

    items: list[FlakyTestItem]
    truncated: bool
    limit: int


# How long a Trunk quarantine may stand before the scoreboard calls it overdue. Trunk itself never
# expires a quarantine, so this deadline is the product's own accountability bar.
TRUNK_QUARANTINE_TTL_DAYS = 15


@dataclass(frozen=True)
class TrunkQuarantinedTest:
    """One test Trunk currently quarantines, aged against ``TRUNK_QUARANTINE_TTL_DAYS``.

    Rows come from the synced TrunkIo ``QuarantinedTests`` warehouse table. Ownership is the
    repository's own, resolved from ``owners.yaml`` / ``product.yaml`` for the test's file: a test
    the repository does not place, or whose path no team claims, aggregates under ``'unowned'``.
    """

    # Runner label derived from Trunk's uploader-specific 'parent' field: 'pytest', 'jest',
    # 'playwright', 'rust', or 'storybook'. Free-form on purpose; Trunk ingests suites the
    # CITestRunner enum does not model.
    runner: str
    # Runner-native test id reconstructed from Trunk's (file, classname, name) key.
    nodeid: str
    # Repo-relative path of the test's file, empty when neither the repository nor Trunk places it.
    file: str
    owner_team: str
    # Trunk's health verdict on the test, e.g. 'flaky' or 'broken'.
    status: str
    quarantined_at: datetime
    age_days: int
    overdue: bool
    # The Trunk app's page for this test; None when the row has no URL and no org slug or test id.
    trunk_url: str | None


@dataclass(frozen=True)
class TrunkQuarantineTeamDebt:
    """One owning team's share of the standing Trunk quarantine debt."""

    owner_team: str
    test_count: int
    overdue_count: int
    oldest_age_days: int


@dataclass(frozen=True)
class TrunkQuarantineDebt:
    """The standing Trunk quarantine debt: every currently quarantined test with its owning team,
    age, and whether it has outlived the TTL, plus the per-team rollup. ``available`` is false when
    no TrunkIo source has the QuarantinedTests endpoint synced — that is not an error."""

    available: bool
    # False when the repository's ownership files could not be read, which leaves every test
    # 'unowned'. A board that says so beats one that reads as "nobody owns this debt".
    owners_resolved: bool
    ttl_days: int
    # The 'owner/name' repository the debt was read for; test file paths are relative to it.
    repository: str
    # The Trunk app's flaky-tests page for this repository; None when the source has no org slug.
    trunk_url: str | None
    teams: list[TrunkQuarantineTeamDebt]
    tests: list[TrunkQuarantinedTest]
    # ``teams`` rolls up only the returned ``tests``, so when ``truncated`` its counts are lower bounds.
    truncated: bool
    limit: int


@dataclass(frozen=True)
class TeamCIHealthItem:
    """One owning team's rollup of the CI test surfaces it owns, with equal-length
    previous-window twins so a caller can render honest deltas.

    Ownership rides on the spans themselves (the CI emitter stamps ``test.owner_team``
    from the repo's ownership map at emission time); spans with no stamp aggregate
    under the literal team ``'unowned'``. See ``FLAKY_TEST_SIGNAL_CAVEAT`` for why
    every figure is an absolute count, never a rate.
    """

    # Owning team slug from the repo's owners.yaml map, or 'unowned' for unstamped spans.
    owner_team: str
    # Owned tests one commit was seen both failing and passing: the same proof, and the same word,
    # the test-health queue's `confirmed_flake` uses.
    flaky_test_count: int
    flaky_test_count_prior: int
    # Owned tests that failed with no such proof and still hit the blast-radius bar. Not flakes.
    regression_test_count: int
    regression_test_count_prior: int
    # Distinct runs where at least one owned test failed or errored. One run that failed many of the
    # team's tests counts once, so these are never a sum of the per-test run counts.
    failed_run_count: int
    failed_run_count_prior: int
    same_commit_recovery_run_count: int
    same_commit_recovery_run_count_prior: int
    # Distinct runs where an owned test recorded a tolerated failure while quarantined: already
    # masked, still failing.
    quarantined_failed_run_count: int
    quarantined_failed_run_count_prior: int
    # Most recent failure, recovery, or quarantined-failure run across the team's owned tests,
    # either window. None for a team present only through the census (no CI signal recorded).
    last_seen_at: datetime | None
    # Test files the team owns per the daily owners.yaml census; None until a census event
    # exists for the repository.
    test_file_count: int | None = None
    # The latest census value at or before the window start, for the trend.
    test_file_count_prior: int | None = None
    # Merged PRs authored by the team's members in the window, bots excluded; None when the
    # team_members snapshot isn't synced.
    merged_pr_count: int | None = None
    merged_pr_count_prior: int | None = None


@dataclass(frozen=True)
class TeamCIHealthList:
    """The per-team CI health roster over a window (same {items, truncated, limit} shape as
    ``FlakyTestList``). Teams compare as organizational owners of code surfaces; this list
    never aggregates by author.
    """

    items: list[TeamCIHealthItem]
    truncated: bool
    limit: int


@dataclass(frozen=True)
class TeamTestSignal:
    """One owned test's flaky signal across the current window and its equal-length prior
    window, the pair behind a before-vs-after slope reading. Signal = failed + error +
    pass-on-retry spans (quarantined failures excluded: already-masked noise).
    """

    runner: CITestRunner
    nodeid: str
    selector: str
    signal_count: int
    signal_count_prior: int
    last_seen_at: datetime


@dataclass(frozen=True)
class TeamCIActivity:
    """One team's detail assembly: the per-test current-vs-prior signal pairs over the
    window and its equal-length prior twin, capped at the test limit.
    """

    owner_team: str
    tests: list[TeamTestSignal]
    truncated_tests: bool


@dataclass(frozen=True)
class TeamMergeTrendPoint:
    """One day of the team's merged-PR timing: the median and average open→merge over the
    PRs the team's members merged that day. Both are None on a day the team merged nothing;
    ``merged_count`` says how many merges back them.
    """

    day: datetime
    median_seconds: float | None
    average_seconds: float | None
    merged_count: int


@dataclass(frozen=True)
class TeamMergeTrend:
    """A team's time-to-merge trend over the window. Attribution is PR author login →
    GitHub org team membership (the ``team_members`` snapshot); only team-level medians
    are surfaced, never per-member figures or cross-team rankings (SPEC §2/§6).
    """

    owner_team: str
    # False when the source has no team_members snapshot synced: the chart has no honest
    # team attribution, as opposed to "synced but this team merged nothing".
    has_membership_data: bool
    points: list[TeamMergeTrendPoint]


@dataclass(frozen=True)
class CIStatusRollup:
    """A PR's CI, collapsed from the latest workflow run per workflow on its head
    SHA. Counts can lag until the ``workflow_run`` webhook settles a run that
    completes after newer runs land (SPEC §7) — treat ``pending`` as unsettled.
    """

    runs: int
    passing: int
    failing: int
    pending: int
    # Completed without a verdict (cancelled, skipped, neutral, action_required). The four counts
    # partition `runs`, so an all-cancelled PR is not mistaken for a passing one.
    inconclusive: int
    # The workflow names behind `failing`, sorted — what the UI names under the CI tag.
    failing_workflows: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class PushCISample:
    """One CI round (push) on a pull request, for the compact push-history sparkline:
    when the round started, its wall-clock CI time, and its verdict.
    """

    head_sha: str
    # Earliest run start on this push.
    started_at: datetime
    # Earliest start to latest completed end among this push's runs that did CI work. A no-op run settles
    # in seconds without a failure and sets neither end. None until a run that did CI work completes.
    wall_seconds: int | None
    # Any latest-per-workflow run on this push reached a decisive failure verdict.
    failed: bool
    # Any latest-per-workflow run on this push hasn't completed yet.
    pending: bool


@dataclass(frozen=True)
class PullRequestListItem:
    """One row of the PR list: the PR plus its head-SHA CI rollup. No ``id`` or
    ``head_sha`` — this is a display/triage row, not the full ``PullRequest``.
    """

    number: int
    title: str
    author: Author
    repo: RepoRef
    state: PRState
    is_draft: bool
    created_at: datetime
    merged_at: datetime | None
    # merged_at - created_at; coarse (fuses draft + ready-for-review time). None until merged.
    open_to_merge_seconds: int | None
    # merged_at minus the LAST observed ready_for_review transition, falling back to created_at
    # for a merged PR verifiably never drafted. None when unmerged, re-drafted, or not observed
    # (the PR's life isn't fully inside the synced issue-event window); never "never drafted".
    ready_to_merge_seconds: int | None
    labels: list[str]
    ci: CIStatusRollup
    # CI triggers attributed to this PR: distinct head SHAs across its workflow runs (a run
    # carries the PR it ran for in ``pull_requests``). Fork-PR runs are unattributed.
    pushes: int
    # Workflow runs attributed to this PR that were a 2nd+ attempt (a re-run).
    rerun_cycles: int
    # Estimated CI cost in USD summed over this PR's jobs (billable runners only); None when nothing
    # was costable or the job-level source (``github_workflow_jobs``) isn't synced. See logic/cost.py.
    estimated_cost_usd: float | None = None
    # Billable (self-hosted) minutes summed over this PR's jobs; None when the job source isn't synced.
    billable_minutes: float | None = None
    # This PR's CI rounds oldest-first, capped to the most recent pushes (see the list query) — the
    # push-history sparkline. ``pushes`` stays the uncapped count.
    push_history: list[PushCISample] = field(default_factory=list)


@dataclass(frozen=True)
class PullRequestList:
    """A page of the PR list plus an explicit truncation signal. ``items`` is capped
    at ``limit`` (newest first); ``truncated`` is True when more pull requests match
    after this page. Surfaced so a consumer never mistakes a capped page for the whole
    set — the aggregate counts in ``CICardSummary`` can legitimately exceed
    ``len(items)`` when ``truncated`` is True.
    """

    items: list[PullRequestListItem]
    truncated: bool
    limit: int


@dataclass(frozen=True)
class AttentionPullRequestList:
    """Open pull requests that need attention: failing CI, or stuck by the ``CICardSummary`` rule.
    Failing first, then newest. ``items`` holds at most ``limit``; ``total`` counts every match, so
    a consumer can say how many it did not show.
    """

    items: list[PullRequestListItem]
    total: int
    limit: int


@dataclass(frozen=True)
class BranchPRMatch:
    """A pull request a git branch resolves to — the cross-product link seam so a caller
    (e.g. the LLM analytics UI) can turn a git branch into a PR detail link. ``repo`` is 'owner/name'.
    ``title`` / ``state`` are null only when the snapshot carries no value for them.
    """

    repo: str
    number: int
    title: str | None
    state: str | None


@dataclass(frozen=True)
class CICardSummary:
    """Headline counts for the open-PR backlog. ``failing_ci`` rests on the
    head-SHA CI join and can lag (see ``CIStatusRollup``).
    """

    open_prs: int
    repos: int
    # Open, non-draft, non-bot PRs older than 7 days.
    stuck: int
    # Open PRs with at least one failing latest CI run.
    failing_ci: int


@dataclass(frozen=True)
class WorkflowHealthBucket:
    """One time bucket of a workflow's run history; empty buckets are zero-filled. The
    bucket width (hour / day / week) is set per item in ``WorkflowHealthItem.granularity``
    to fit the window. ``failures`` is decisive failures only, matching the CI rollup —
    skipped, cancelled, neutral, and action_required runs are neither
    successes nor failures, so they must not be treated as non-passing.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday).
    bucket_start: datetime
    run_count: int
    completed: int
    successes: int
    failures: int


@dataclass(frozen=True)
class QuarantineEntry:
    """One selector from a repo's checked-in ``.test_quarantine.json``, enriched
    with read-side expiry classification."""

    id: str
    runner: str
    reason: str
    owner: str
    issue: str
    added: date
    expires: date
    mode: QuarantineMode
    lifecycle: QuarantineLifecycle
    # Negative once past expiry.
    days_until_expiry: int
    selector_kind: QuarantineSelectorKind


@dataclass(frozen=True)
class QuarantineFile:
    """A repo's parsed quarantine file. ``available`` is False when no file
    exists — that is not an error. Parsing is fail-open to match the enforcement
    readers: malformed entries land in ``parse_errors`` while well-formed ones
    are kept, and unknown entry fields only warn.
    """

    available: bool
    # Most urgent first (overdue, in_grace, expiring_soon, active), then by expiry.
    entries: list[QuarantineEntry]
    parse_errors: list[str]
    parse_warnings: list[str]
    # None in local-dev mode, where the server's own checkout is read.
    repo: RepoRef | None
    source_url: str
    generated_at: datetime


@dataclass(frozen=True)
class QuarantineRequest:
    """A request to mutate a repo's ``.test_quarantine.json`` via a PR. ``selector`` is
    required for every action. ``reason``/``owner``/``expires``/``mode`` drive
    ``quarantine`` and ``extend`` and are ignored by ``remove``; ``issue`` carries the
    existing tracking issue forward on ``extend`` (``quarantine`` files a new one and
    overrides it). ``repo`` is an optional ``owner/name`` override; it defaults to the
    team's most active repo, matching the read endpoint.
    """

    # Named 'operation', not 'action': a bare 'action' enum field collides with other
    # serializers' 'action' enums in the OpenAPI spec and churns their generated types.
    operation: QuarantineRequestAction
    selector: str
    runner: QuarantineRunner | None = None
    repo: str | None = None
    reason: str = ""
    owner: str = ""
    issue: str = ""
    expires: date | None = None
    mode: QuarantineMode = QuarantineMode.RUN


@dataclass(frozen=True)
class QuarantineRequestResult:
    """Outcome of a quarantine write: the opened PR, the tracking issue (empty for
    ``extend``/``remove``), and the branch the PR was opened from.
    """

    pr_url: str
    issue_url: str
    branch: str


@dataclass(frozen=True)
class WorkflowHealthItem:
    """Per-workflow CI health over a window. ``success_rate`` is over conclusive runs
    (success or a decisive failure); ``p50_seconds``/``p95_seconds`` are over successful
    runs only because cancelled, skipped, and failed runs end early. Each is ``None``
    when the window has no qualifying runs.
    """

    repo: RepoRef
    workflow_name: str
    run_count: int
    successful_run_count: int
    # Completed runs that reached a pass or decisive failure verdict. This is the denominator for
    # success_rate and the sample-size gate for verdict-based signals.
    conclusive_run_count: int
    success_rate: float | None
    p50_seconds: float | None
    p95_seconds: float | None
    last_failure_at: datetime | None
    # Whether the most recent completed run was a decisive failure.
    # None when nothing has completed in the window. Drives the OK/RED status badge — a
    # bool, not the raw conclusion, because the data carries conclusions outside
    # WorkflowConclusion (e.g. action_required) that would fail validation here.
    latest_run_failed: bool | None
    # Raw conclusion of that most recent completed run ('success' / 'cancelled' / 'skipped' / ...), so the
    # UI can tell a real pass from a cancelled/skipped run (both have latest_run_failed false). None when
    # nothing has completed. A str, not WorkflowConclusion, because the data carries values outside the enum.
    latest_run_conclusion: str | None
    latest_run_id: int | None
    latest_run_attempt: int | None
    # Bucket width of the history series, chosen to fit the window: 'hour', 'day', or 'week'.
    granularity: str
    # Run history across the whole window, oldest first, zero-filled, bucketed by `granularity`.
    buckets: list[WorkflowHealthBucket]
    # Billable (self-hosted) minutes + estimated cost over this workflow's jobs in the window; None when
    # the job-level source isn't synced (run-level health alone carries no runner tier).
    billable_minutes: float | None = None
    estimated_cost_usd: float | None = None
    # Runs in the window that were a 2nd+ attempt.
    rerun_cycles: int = 0
    # Success rate over the equal-length window before date_from; None when it had no conclusive runs.
    success_rate_prev: float | None = None
    # Successful runs lasting at least 10 seconds. Zero when percentiles fall back to all-fast runs,
    # so duration comparisons can reject those fallback samples with their minimum-sample gate.
    percentile_run_count: int = 0
    # Runs on merge-queue gate branches in the window, counted regardless of the branch/run_scope
    # filter, so the list can rank queue-gating workflows (the closest proxy for a required check)
    # even when a scope is active.
    merge_queue_run_count: int = 0

    latest_ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class CostPerMergeBucket:
    """One time bucket of the repo's CI cost normalized by merged PRs — the "is CI spend per shipped
    change trending up" series. ``cost_per_merge_usd`` is the headline: estimated Depot cost over a
    trailing window ending at this bucket (24 h / 7 d / 4 w to match the grain) divided by PRs merged
    in the same trailing window. The rolling ratio exists because a strict per-bucket division has a
    hole in every bucket that shipped nothing and pairs spend with merges that usually happened a
    bucket later. Cost counts by run start and merges by merge time — the same coarse alignment the
    daily depot tooling uses. ``estimated_cost_usd`` and ``merges`` stay bucket-local (the raw inputs);
    empty buckets are zero-filled: ``merges`` 0, cost None.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday).
    bucket_start: datetime
    # Estimated Depot CI cost (USD) of all runs started in this bucket. None when nothing was costable
    # (no billable self-hosted Linux jobs, or the job source isn't synced).
    estimated_cost_usd: float | None
    # PRs merged in this bucket (all authors, bots included — matches the cost numerator's population).
    merges: int
    # Trailing-window cost / trailing-window merges (window sized to the grain). None when the trailing
    # window had no merges or no costable cost, so a dead stretch is never shown as an infinite or zero
    # cost-per-merge.
    cost_per_merge_usd: float | None


@dataclass(frozen=True)
class TimeToGreenBucket:
    """One time bucket of the repo's median time-to-green: p50 wall clock from a PR push round's
    first run start until every workflow on that head SHA first completed benign (merge-queue gates
    and partially-attributed fork rounds excluded). A flake re-run stretches the wall to its
    recovery; a re-fire after green does not, though a workflow first firing late on the SHA (as
    marking a draft ready does) stretches it by the wait that preceded it. ``p50_seconds`` is None
    for a bucket with no fully green round (a gap, not instant CI); the UI carries the last known
    value forward.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday). Keyed on round start.
    bucket_start: datetime
    # Median seconds from round start to all-green. None when the bucket had no fully green round.
    p50_seconds: float | None


@dataclass(frozen=True)
class PassRateBucket:
    """One time bucket of the repo's CI pass rate: successful runs divided by conclusive runs
    (success or a decisive failure) across all branches. ``success_rate`` is None for a bucket
    with no conclusive run, so the trend has a gap instead of a false 0% rate.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday).
    bucket_start: datetime
    # Fraction (0-1) of conclusive runs that succeeded. None when no run reached a verdict.
    success_rate: float | None


@dataclass(frozen=True)
class OpenToMergeBucket:
    """One time bucket of the repo's median time-to-merge: the p50 of ``merged_at - created_at`` over PRs
    merged in this bucket, bots and drafts excluded (the locked cycle-time recipe). Coarse by design (draft
    and ready time fused). ``p50_seconds`` is None for a bucket where nothing merged (a gap, not instant
    merges); the UI carries the last known value forward rather than dipping the trend to zero.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday). Keyed on merge time.
    bucket_start: datetime
    # Median merged_at - created_at seconds over PRs merged in this bucket. None when nothing merged.
    p50_seconds: float | None


@dataclass(frozen=True)
class ReadyToMergeBucket:
    """One time bucket of the repo's median cycle time: p50 of per-PR ``ready_to_merge_seconds``
    (SPEC §6) over PRs merged in this bucket, bots and drafts excluded. ``p50_seconds`` is None
    for a bucket with no observed value (a gap, not instant merges); the UI carries the last known
    value forward.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday). Keyed on merge time.
    bucket_start: datetime
    # Median per-PR ready_to_merge_seconds over PRs merged in this bucket. None when no observed value.
    p50_seconds: float | None


@dataclass(frozen=True)
class RevertShareBucket:
    """One time bucket of reverts among the repo's merges: PRs merged in the bucket whose title
    names a revert (``logic/reverts.py``), over every PR merged in it, all authors and bots
    included. Keyed on the revert's own merge time, not on the change it undid. Empty buckets are
    zero-filled with 0 merges and a None share, so a quiet stretch is never shown as 0% reverted.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday). Keyed on merge time.
    bucket_start: datetime
    merged_pr_count: int
    reverting_pr_count: int
    # None when nothing merged in the bucket.
    revert_share: float | None


class PullRequestAuthorship(LabeledStrEnum):
    BOT = "bot", "Bot account"
    AGENT_CONTEXT = "agent_context", "Agent context filled in"
    NO_AGENT_CONTEXT = "no_agent_context", "No agent context"


class PullRequestApproval(LabeledStrEnum):
    HUMAN = "human", "Approved by a person"
    AUTOMATED_ONLY = "automated_only", "Approved by bots only"
    NONE = "none", "No approval before merge"


@dataclass(frozen=True)
class AuthorshipRevertOutcome:
    authorship: PullRequestAuthorship
    merged_pr_count: int
    reverted_pr_count: int
    reverted_share: float | None


@dataclass(frozen=True)
class ApprovalRevertOutcome:
    approval: PullRequestApproval
    merged_pr_count: int
    reverted_pr_count: int
    reverted_share: float | None


@dataclass(frozen=True)
class RevertedPullRequest:
    number: int
    title: str
    merged_at: datetime
    authorship: PullRequestAuthorship
    approval: PullRequestApproval | None
    reverting_pr_number: int
    reverted_at: datetime
    merge_to_revert_seconds: int


@dataclass(frozen=True)
class RevertOutcomes:
    merged_pr_count: int
    reverted_pr_count: int | None
    reverted_share: float | None
    body_data_available: bool
    review_data_available: bool
    by_authorship: list[AuthorshipRevertOutcome]
    by_approval: list[ApprovalRevertOutcome]
    reverted_pull_requests: list[RevertedPullRequest]
    truncated: bool
    limit: int


class DeliveryStage(LabeledStrEnum):
    """A pre-merge leg of a PR's path to production, named for the timestamps that bound it.

    - ``OPEN_TO_GATE``: ``created_at`` to the PR's first merge-queue gate run starting; review,
      rework, idle time, and the wait for a queue slot stay fused here.
    - ``GATE_TO_MERGE``: that gate run starting to ``merged_at``.

    The post-merge leg is ``DoraOverview.median_merge_to_deploy_seconds``.
    """

    OPEN_TO_GATE = "open_to_gate"
    GATE_TO_MERGE = "gate_to_merge"


@dataclass(frozen=True)
class DeliveryStageTiming:
    """One leg's timings over the PRs where both of its bounds were observed. ``pr_count`` is
    that leg's own denominator: a PR that skipped the queue has no gate legs."""

    stage: DeliveryStage
    median_seconds: float | None
    p90_seconds: float | None
    pr_count: int


@dataclass(frozen=True)
class DeliveryPipeline:
    """Where a change's wall-clock time goes between opening a PR and its merge.

    Bots and drafts excluded, per the locked cycle-time recipe; the merge-queue fields on
    ``RepoOverview`` count all authors instead. The leg medians do not sum to a cycle-time
    median: a median of sums is not a sum of medians.
    """

    merged_pr_count: int
    # A leg with no observed pair still ships, with a zero count and None timings, so a
    # consumer renders the whole pipeline rather than a hole.
    stages: list[DeliveryStageTiming]


@dataclass(frozen=True)
class RepoOverview:
    """Repo-level headline aggregates for the landing page, each with its previous-window twin
    so the UI renders honest deltas. The previous window has the same length as the current one
    and ends where it starts. Cost figures are None when the job-level source isn't synced
    (``jobs_available``); the PR merge median excludes bots and drafts per the locked recipe.
    The chart series are empty when the caller asked to skip them (``include_series=false``) —
    headline-only consumers like the weekly digest shouldn't pay for chart queries they never read.
    """

    run_count: int
    run_count_prev: int
    success_rate: float | None
    success_rate_prev: float | None
    rerun_cycles: int
    rerun_cycles_prev: int
    # All merged PRs in the window, bots included — the merge population that triggered the CI spend,
    # so cost-per-merge ratios use the same denominator as the cost series' bucket-local merges.
    merged_pr_count: int
    merged_pr_count_prev: int
    # Merged PRs whose title names a revert (logic/reverts.py), counted when the revert merges, not
    # when the change it undid did. Same population as merged_pr_count.
    reverting_pr_count: int
    reverting_pr_count_prev: int
    # reverting_pr_count / merged_pr_count. None when nothing merged.
    revert_share: float | None
    revert_share_prev: float | None
    # Coarse by design: merged_at - created_at (draft + ready time fused), median over PRs merged in the window.
    median_open_to_merge_seconds: float | None
    median_open_to_merge_seconds_prev: float | None
    # The precise companion (SPEC §6): median per-PR ready_to_merge_seconds over merged PRs with an
    # observed value. None means "not observed" (issue events unsynced or out of window), never zero.
    median_ready_to_merge_seconds: float | None
    median_ready_to_merge_seconds_prev: float | None
    billable_minutes: float | None
    billable_minutes_prev: float | None
    estimated_cost_usd: float | None
    estimated_cost_usd_prev: float | None
    # estimated_cost_usd / merged_pr_count (all authors). None without cost data or merges.
    cost_per_merge_usd: float | None
    cost_per_merge_usd_prev: float | None
    # The slice of billable_minutes spent on merge-queue batch branches, broken out so queue-settings
    # changes show up as their own delta instead of hiding inside the total.
    merge_queue_billable_minutes: float | None
    merge_queue_billable_minutes_prev: float | None
    # The slice of billable_minutes whose jobs ran on the Depot CI engine, not on GitHub Actions.
    depot_ci_billable_minutes: float | None
    depot_ci_billable_minutes_prev: float | None
    # Merge-queue landing stats, over merged PRs with at least one corroborated gate run
    # (logic/merge_queue.py). All authors, bots included: these measure the queue's mechanics,
    # not author behavior.
    merge_queue_merged_pr_count: int
    merge_queue_merged_pr_count_prev: int
    # Median seconds from a PR's first observed gate run starting to its merge, named for what is
    # measured: pending time before gate testing starts is not observable in the GitHub source.
    merge_queue_median_first_gate_to_merge_seconds: float | None
    merge_queue_median_first_gate_to_merge_seconds_prev: float | None
    merge_queue_p90_first_gate_to_merge_seconds: float | None
    merge_queue_p90_first_gate_to_merge_seconds_prev: float | None
    merge_queue_p95_first_gate_to_merge_seconds: float | None
    merge_queue_p95_first_gate_to_merge_seconds_prev: float | None
    merge_queue_p99_first_gate_to_merge_seconds: float | None
    merge_queue_p99_first_gate_to_merge_seconds_prev: float | None
    # Mean distinct gate attempts per queue-landed merge (distinct gate branches, bisection collapsed).
    merge_queue_avg_attempts_per_merge: float | None
    merge_queue_avg_attempts_per_merge_prev: float | None
    # Fraction (0-1) of queue-landed merges that needed more than one gate attempt.
    merge_queue_multi_attempt_merge_share: float | None
    merge_queue_multi_attempt_merge_share_prev: float | None
    # Fraction (0-1) of queue-landed merges with at least one failed gate run before merging: a
    # CI-outcome proxy, not the queue's own eviction record.
    merge_queue_failed_gate_merge_share: float | None
    merge_queue_failed_gate_merge_share_prev: float | None
    # Trunk-recorded outcomes, present only when the team's TrunkIo warehouse source has the opt-in
    # merge-queue endpoint synced; without it consumers fall back to the failed-gate proxy above.
    # Windowed on each entry's last state change, since Trunk keeps no state history.
    merge_queue_trunk_available: bool
    # Fraction (0-1) of concluded queue entries (merged, failed, or cancelled) that ended failed or
    # cancelled, from the queue's own records.
    merge_queue_failed_or_cancelled_share: float | None
    merge_queue_failed_or_cancelled_share_prev: float | None
    # Queue entries flagged skip-the-line (prioritized past the queue order), whatever state they reached.
    merge_queue_skip_the_line_count: int | None
    merge_queue_skip_the_line_count_prev: int | None
    # Median wall clock for a push round to settle fully green over the window: the window-level
    # twin of time_to_green_series, same population and exclusions. None when no fully green rounds.
    median_time_to_green_seconds: float | None
    median_time_to_green_seconds_prev: float | None
    jobs_available: bool
    # 'master' or 'main', picked by observed run volume in the current window.
    default_branch: str
    # Cost-per-merged-PR trend across the window, oldest first, zero-filled, bucketed by
    # `cost_series_granularity`. Empty when the job-level source isn't synced.
    cost_series: list[CostPerMergeBucket]
    # Bucket width of `cost_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    cost_series_granularity: str
    # Time-to-green trend: median wall clock for a PR push round to settle fully green, per bucket,
    # oldest first, bucketed by `time_to_green_series_granularity`. Empty buckets carry None.
    time_to_green_series: list[TimeToGreenBucket]
    # Bucket width of `time_to_green_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    time_to_green_series_granularity: str
    # Pass-rate trend: fraction of conclusive runs (all branches) that succeeded per bucket, oldest first,
    # bucketed by `success_rate_series_granularity`. Empty buckets carry None (no conclusive run).
    success_rate_series: list[PassRateBucket]
    # Bucket width of `success_rate_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    success_rate_series_granularity: str
    # Time-to-merge trend: median open_to_merge_seconds over PRs merged per bucket (bots/drafts excluded),
    # oldest first, bucketed by `open_to_merge_series_granularity`. Empty buckets carry None (nothing merged).
    open_to_merge_series: list[OpenToMergeBucket]
    # Bucket width of `open_to_merge_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    open_to_merge_series_granularity: str
    # Cycle-time trend: median per-PR ready_to_merge_seconds per bucket (bots/drafts excluded),
    # oldest first. Empty when the issue-events table isn't synced; fall back to open_to_merge_series.
    ready_to_merge_series: list[ReadyToMergeBucket]
    # Bucket width of `ready_to_merge_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    ready_to_merge_series_granularity: str
    # Revert trend: reverting merges over all merges per bucket (all authors, bots included), oldest
    # first, zero-filled, bucketed by `revert_share_series_granularity`. Empty buckets carry a None share.
    revert_share_series: list[RevertShareBucket]
    # Bucket width of `revert_share_series`, chosen to fit the window: 'hour', 'day', or 'week'.
    revert_share_series_granularity: str
    # Bots and drafts excluded, unlike the headline counts above.
    delivery_pipeline: DeliveryPipeline


@dataclass(frozen=True)
class DeploymentFrequencyBucket:
    """One time bucket of successful deployments, keyed on the deploy's first success status.
    Empty buckets are zero-filled with 0 — no deploy in a bucket genuinely means nothing shipped.
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday).
    bucket_start: datetime
    # Deployments whose first success status landed in this bucket, within the environment scope.
    deployment_count: int


@dataclass(frozen=True)
class LeadTimeBucket:
    """One time bucket of a per-PR duration distribution over deployed PRs — the box-plot shape
    behind the three lead-time stages (open to merge, merge to deploy, open to deploy). All
    three series measure the SAME population: merged PRs attributed to a successful deployment
    (containment resolved through the deploy's head commit; bots and drafts excluded, per the
    locked cycle-time recipe), keyed on deploy time — a PR lands in the bucket its deploy
    succeeded in, so the stages decompose against each other bucket by bucket.
    Buckets where nothing deployed carry ``deployed_pr_count`` 0 and null stats (a gap).
    """

    # Bucket start, aligned to the granularity (top of hour / midnight / Monday).
    bucket_start: datetime
    # PRs whose first post-merge successful deployment landed in this bucket.
    deployed_pr_count: int
    # Distribution of the stage's duration, in seconds, over those PRs — the six-number
    # summary a box plot draws (box p25→p75, median line, mean marker, whiskers), plus
    # p5/p95, the whisker pair the outlier-excluding view draws instead of min/max.
    min_seconds: float | None
    p05_seconds: float | None
    p25_seconds: float | None
    p50_seconds: float | None
    mean_seconds: float | None
    p75_seconds: float | None
    p95_seconds: float | None
    max_seconds: float | None


@dataclass(frozen=True)
class DoraOverview:
    """DORA-style deploy metrics over the window, each headline with its previous-window twin.

    Built from the GitHub ``deployments`` + ``deployment_statuses`` warehouse pair. The four DORA
    quadrants map onto honest fields: deployment frequency and merge-to-deploy lead time are
    computed directly; change failure rate and time-to-restore have no incident link yet, so they
    ship as deploy-status proxies under names that say what is actually measured
    (``failed_deployment_share``, ``median_failed_deploy_to_next_success_seconds``).

    ``deploy_data_available`` is False when the deploy tables aren't synced — every other field is
    then empty/None, never a fake zero. A ``github_team`` filter narrows only the PR-scoped
    merge-to-deploy figures (deploy counts are repo events, not team events); when membership data
    isn't synced the filter can't be honored, so those figures go empty rather than silently
    unfiltered (``has_membership_data``).
    """

    # False when the deployments/deployment_statuses tables aren't synced for the selected repo.
    deploy_data_available: bool
    # Display label only; selected_environments carries the exact names without delimiter ambiguity.
    environment_scope: str
    # Distinct persistent environments deployed to in the scan window, most-deployed first — the
    # picker's options. Transient environments are omitted but stay reachable by exact name.
    environments: list[str]
    selected_environments: list[str]
    # True when the optional team-membership snapshot is synced (the github_team filter's substrate).
    has_membership_data: bool
    # Distinct GitHub team slugs from the membership snapshot, sorted — the team picker's options.
    github_teams: list[str]
    # Deployments whose first success status landed in the window, within the environment scope.
    deployment_count: int
    deployment_count_prev: int
    # deployment_count normalized by the window length in days. Null only when the deploy tables aren't synced.
    deployments_per_day: float | None
    deployments_per_day_prev: float | None
    # Median seconds from a PR's merge to the first successful deployment containing it —
    # containment resolved through the deploy's head commit, not the deploy's success time
    # (bots/drafts excluded; narrowed by github_team when given). Keyed on deploy time.
    median_merge_to_deploy_seconds: float | None
    median_merge_to_deploy_seconds_prev: float | None
    # Median seconds from a PR's open to the first successful deployment containing it — the
    # full-span twin of the merge-to-deploy median over the same deployed-PR population.
    median_open_to_deploy_seconds: float | None
    median_open_to_deploy_seconds_prev: float | None
    # PRs first deployed in the window (the population behind the medians and the box plot).
    deployed_pr_count: int
    deployed_pr_count_prev: int
    # Deployments with at least one failure/error status, keyed on the first failure time.
    failed_deployment_count: int
    failed_deployment_count_prev: int
    # failed deployments / deployments that reached any outcome (success or failure). A change
    # failure *proxy*: no incident data is linked, so a deploy that succeeded but broke production
    # is not counted. None when nothing reached an outcome.
    failed_deployment_share: float | None
    failed_deployment_share_prev: float | None
    # Median seconds from a deployment's first failure status to the next successful deployment in
    # the same environment. A time-to-restore *proxy*: recovery by anything other than a deploy is
    # invisible, and failures not yet recovered are excluded. None when no failed deploy recovered.
    median_failed_deploy_to_next_success_seconds: float | None
    median_failed_deploy_to_next_success_seconds_prev: float | None
    # PRs merged in the window (bots/drafts excluded; narrowed by github_team when given) — the
    # denominator behind unattributed_merged_pr_share.
    merged_pr_count: int
    # Share of merged_pr_count no successful in-scope deployment attributed: recent merges still
    # waiting for their deploy, plus merges whose deploy the scope or scan bounds miss. None when
    # nothing merged in the window.
    unattributed_merged_pr_share: float | None
    # The newest deployment status row synced, any environment — how fresh the deploy data is.
    # Windows ending after this instant undercount. None when the deploy tables are empty.
    latest_deploy_status_at: datetime | None
    # Successful deployments per bucket across the window, oldest first, zero-filled.
    deployment_frequency_series: list[DeploymentFrequencyBucket]
    # Merge-to-deploy distribution per bucket across the window, oldest first — the box-plot series.
    merge_to_deploy_series: list[LeadTimeBucket]
    # Open-to-merge distribution over the SAME deployed PRs and buckets as merge_to_deploy_series,
    # so the two stages compare bucket by bucket. Not the all-merged-PRs cycle time.
    open_to_merge_series: list[LeadTimeBucket]
    # Open-to-deploy distribution over the same deployed PRs and buckets: the full open → first
    # successful deploy span the two stages above compose into.
    open_to_deploy_series: list[LeadTimeBucket]
    # Bucket width of every series: the caller's granularity when given, else chosen to fit
    # the window: 'hour', 'day', or 'week'.
    series_granularity: str


@dataclass(frozen=True)
class CurrentBranchHealth:
    """Current default-branch CI verdict over the last 24 hours.

    Counts cover every workflow with a completed run; names are a bounded preview for UI copy.
    """

    default_branch: str
    settled_workflows: int
    failing_workflows: int
    failing_workflow_names: list[str]


@dataclass(frozen=True)
class MasterFailureGroup:
    """One group of default-branch failures: a (workflow, de-sharded failing job) signature with
    its run count and first/last seen — the error-tracking-style triage row. ``failed_job`` is ''
    when the job-level source isn't synced and the group degrades to workflow level.
    """

    repo: RepoRef
    workflow_name: str
    failed_job: str
    run_count: int
    first_seen: datetime
    last_seen: datetime
    # The most recent failing run in the group — the drill-down anchor.
    latest_run_id: int
    latest_ci_engine: CIEngine | None = None


# The sparkline is a fixed-width hourly histogram; the width is the contract so a caller can render
# it without inspecting the array length. 24 slots = the last 24 hours, oldest first.
BROKEN_TEST_SPARKLINE_HOURS = 24


@dataclass(frozen=True)
class BrokenTestRow:
    """One classified CI-failure fingerprint — a distinct failing test/error, with its recent
    behavior and the classifier's verdict. Aggregated from the fingerprinted failure lines
    (``engineering_analytics_ci_failures``) over the analysis window, joined to the latest
    default-branch job status for the ``state``.

    ``trend_24h`` is a ``BROKEN_TEST_SPARKLINE_HOURS``-slot hourly failure count (oldest first)
    for the row sparkline — all zeros when nothing failed in the last day. ``latest_run_id`` is the
    most recent failing run, the anchor a drill-down passes to ``run_failure_logs`` for the log lines.
    """

    fingerprint: str
    # The pytest node id from the FAILED line (the failing test's identity).
    test_id: str
    # The normalized trailing failure detail shared across runs of the same failure; '' when none.
    error_signature: str
    # The CI job the failure most recently came from — the key joined to default-branch job status.
    job_name: str
    # 'owner/name' the failure belongs to.
    repo: str
    state: BrokenTestState
    first_seen: datetime
    last_seen: datetime
    # Total failure lines for this fingerprint in the window (absolute count, never a rate).
    occurrences: int
    # Distinct branches the failure appeared on.
    branches: int
    # Failure lines on the default branch (master/main) — 0 means it never hit trunk.
    master_hits: int
    latest_run_id: int
    latest_branch: str
    trend_24h: list[int] = field(default_factory=list)

    latest_ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class BrokenTestsResult:
    """The broken-tests panel payload: classified failure fingerprints ranked by triage urgency
    (breaking trunk first), plus the default-branch jobs whose latest completed run is red — the
    "what's on fire right now" summary. ``rows`` is capped at ``limit`` with a ``truncated`` flag,
    same shape as ``FlakyTestList``. ``window_days`` is the analysis window the counts cover.
    """

    rows: list[BrokenTestRow]
    # Default-branch job names whose latest completed run is failing — drives the summary banner.
    breaking_master_jobs: list[str]
    window_days: int
    truncated: bool
    limit: int


@dataclass(frozen=True)
class RunFailureLogs:
    """Thinned CI failure logs for a single workflow run, grouped by failed job. Same log substrate
    as ``CIFailureLogs`` but keyed directly by run id, for surfaces that aren't PR-scoped (the
    default-branch failures feed and the run page). ``logs_available`` is False when no failure-log
    records exist for the run — it didn't fail, or the logs aged out of the short Logs retention.
    """

    run_id: int
    logs_available: bool
    jobs: list[CIJobFailureLog]
    truncated: bool
    ci_engine: CIEngine | None = None


@dataclass(frozen=True)
class WorkflowJobAggregate:
    """Per-job aggregates for one workflow over a window, one row per de-sharded job name
    (matrix ``(G/N)`` suffix stripped; unexpanded ``${{ matrix.* }}`` templates collapsed).
    ``failure_rate`` is decisive failures over conclusive jobs; ``p50_seconds``/``p95_seconds`` are over
    successful jobs only (cancelled and failed instances end early and would bias a
    duration percentile low); cost is None when every instance ran on an unknown tier."""

    job_name: str
    # Job instances observed in the window (all shards, all attempts).
    job_count: int
    # Distinct raw job names inside the group — the observed matrix width.
    shard_count: int
    # Distinct workflow runs the job appeared in.
    runs_in: int
    # runs_in / the workflow's total runs in the window — below 1.0 means the job is conditional.
    run_share: float | None
    queue_p50_seconds: float | None
    p50_seconds: float | None
    p95_seconds: float | None
    failure_rate: float | None
    # Job instances that ran on a 2nd+ run attempt.
    retry_job_count: int
    billable_minutes: float | None
    estimated_cost_usd: float | None


class DeliveryScopeKind(LabeledStrEnum):
    """Which pull requests a delivery read covers. A scope is always exactly one author, one GitHub
    team, or one pull request, so no delivery read puts people side by side (SPEC §2)."""

    AUTHOR = "author"
    GITHUB_TEAM = "github_team", "GitHub Team"
    PULL_REQUEST = "pull_request"


@dataclass(frozen=True)
class ScopeRepoFigure:
    """One figure measured twice over the same window: over the pull requests in scope, and over
    every non-bot pull request in the repository (the scope included). None means the population
    had nothing to measure, never zero."""

    scope: float | None
    repo: float | None


@dataclass(frozen=True)
class DurationDistribution:
    """The box-plot summary of one per-PR duration, in seconds, over ``pr_count`` pull requests.
    Every statistic is None when ``pr_count`` is 0."""

    pr_count: int
    min_seconds: float | None
    p05_seconds: float | None
    p25_seconds: float | None
    p50_seconds: float | None
    mean_seconds: float | None
    p75_seconds: float | None
    p95_seconds: float | None
    max_seconds: float | None


@dataclass(frozen=True)
class ScopeRepoDistribution:
    scope: DurationDistribution
    repo: DurationDistribution


@dataclass(frozen=True)
class DeliveryLeadTime:
    """Lead time to deploy for one scope against the repository, over the DORA deployed-PR
    population (bots and drafts excluded, containment resolved through the deploy's head commit).

    The distributions cover PRs merged in the window whose first containing deploy succeeded by
    the window end, so the three stages compose. ``deployed_merged_pr_count`` of
    ``merged_pr_count`` reached such a deploy. Deploy failure share and recovery are per deploy and
    one deploy ships many PRs, so they are not attributable to an author or a team and are not part
    of this type.
    """

    deploy_data_available: bool
    # The environment names the lead time was scoped to (production by default).
    environment_scope: str
    merged_pr_count: int
    deployed_merged_pr_count: int
    open_to_deploy: ScopeRepoDistribution
    open_to_merge: ScopeRepoDistribution
    merge_to_deploy: ScopeRepoDistribution


@dataclass(frozen=True)
class DeliverySummary:
    """Delivery and CI friction for one author's or one GitHub team's pull requests, each figure
    against the repository.

    Populations: PRs merged in the window, bots and drafts excluded, unless a field says otherwise.
    Medians are per merged PR. The ``*_available`` flags say which optional source backs a figure;
    a figure whose source is missing is None rather than a fake zero.
    """

    scope_kind: DeliveryScopeKind
    # The author login or the GitHub team slug.
    scope: str
    # A team scope needs the membership table; without it the scope matches no pull requests.
    has_membership_data: bool
    # The optional sources behind the figures.
    jobs_available: bool
    review_data_available: bool
    ready_data_available: bool
    # Plain counts: no repo figure, because comparing volume ranks people.
    opened_pr_count: int
    merged_pr_count: int
    open_pr_count: int
    draft_pr_count: int
    # CI spend. Cost includes merge-queue gate runs, which the PR's landing paid for.
    cost_per_merged_pr_usd: ScopeRepoFigure
    billable_minutes_per_merged_pr: ScopeRepoFigure
    cost_per_push_usd: ScopeRepoFigure
    total_cost_usd: float | None
    total_billable_minutes: float | None
    push_count: int
    # Getting merged.
    median_ready_to_merge_seconds: ScopeRepoFigure
    p90_ready_to_merge_seconds: ScopeRepoFigure
    median_ready_to_first_approval_seconds: ScopeRepoFigure
    median_first_approval_to_merge_seconds: ScopeRepoFigure
    before_first_approval_share: ScopeRepoFigure
    pushes_after_approval_per_merged_pr: ScopeRepoFigure
    merge_queue_attempts_per_merged_pr: ScopeRepoFigure
    failed_merge_queue_share: ScopeRepoFigure
    lead_time: DeliveryLeadTime


class ComparisonTeamBasis(LabeledStrEnum):
    """Why a delivery comparison shows the teams it shows. The candidates are the author's GitHub teams
    with evidence of owning code (the ownership census or a review request), or every team of an author
    without such a team."""

    # The pull request in focus asked these teams of the author's to review.
    PULL_REQUEST = "pull_request"
    # The author's team that the author's pull requests asked to review most often in the window. Ties
    # keep every tied team.
    REVIEW_REQUESTS = "review_requests"
    # The author is in one candidate team.
    ONLY_TEAM = "only_team"
    # No review request points at one of the author's candidate teams, so every candidate is shown.
    ALL_TEAMS = "all_teams"
    # The author is in no candidate team, or the team membership table is not synced.
    NO_TEAM = "no_team"


@dataclass(frozen=True)
class ReadyToMergeMedians:
    """Medians over one population's pull requests merged in the window, bots and drafts excluded. A
    median is None when no pull request in the population could be measured."""

    merged_pr_count: int
    ready_to_merge_seconds: float | None
    p90_ready_to_merge_seconds: float | None
    ready_to_first_approval_seconds: float | None
    first_approval_to_merge_seconds: float | None
    # The share of all ready-to-merge hours spent before the first approval, as in the delivery summary.
    before_first_approval_share: float | None


@dataclass(frozen=True)
class PullRequestReadyToMerge:
    """One merged pull request measured the way the medians measure every pull request."""

    number: int
    ready_to_merge_seconds: float | None
    ready_to_first_approval_seconds: float | None
    first_approval_to_merge_seconds: float | None
    before_first_approval_share: float | None


@dataclass(frozen=True)
class TeamReadyToMergeMedians:
    github_team: str
    # Over the pull requests by the team's members, the same population as a github_team delivery scope.
    # None when too few other authors merged in the window: the author could read a teammate's value back.
    medians: ReadyToMergeMedians | None


class FrictionGroup(LabeledStrEnum):
    """The kinds of friction an author meets, each a share of the friction score."""

    CI = "ci", "CI"
    REVIEW = "review"
    QUEUE = "queue"
    REWORK = "rework"


@dataclass(frozen=True)
class FrictionGroupShare:
    group: FrictionGroup
    # This group's part of the author's score, in the same "× typical" unit. The parts add up to the score.
    score: float


@dataclass(frozen=True)
class AuthorFriction:
    """What the dev loop put one author through, as a multiple of the typical author (1.0).

    Friction counts only what happened to the author, never how much or how fast they ship (SPEC §2).
    ``rank`` orders experiences, and ``rank_low``..``rank_high`` is the band it stays in when the author's
    pull requests are resampled, so a reader sees how settled a position is.
    """

    author: str
    avatar_url: str
    score: float
    groups: list[FrictionGroupShare]
    pr_count: int
    rank: int
    rank_low: int
    rank_high: int
    # The author's GitHub teams, empty when the membership table is not synced.
    teams: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TeamFriction:
    """A team's median member friction. Shown only above a floor of scored members, so one or two people
    never read as a team's figure (SPEC §2)."""

    github_team: str
    median_score: float
    scored_author_count: int


@dataclass(frozen=True)
class PullRequestFrictionItem:
    """One pull request's friction, as a multiple of the typical pull request in the repository."""

    number: int
    repo_owner: str
    repo_name: str
    title: str
    score: float
    groups: list[FrictionGroupShare]


@dataclass(frozen=True)
class AuthorFrictionDetail:
    available: bool
    window_days: int
    ranked_author_count: int
    has_membership_data: bool
    # None when the author has fewer merged pull requests than a score needs.
    author: AuthorFriction | None
    pr_count: int
    # The author's teams without the author, each only above the floor of other scored members.
    teams: list[TeamFriction]
    pull_requests: list[PullRequestFrictionItem]


@dataclass(frozen=True)
class PullRequestFrictionBreakdown:
    """One merged pull request's friction, and the counts from the per-PR friction view behind it."""

    score: float
    groups: list[FrictionGroupShare]
    flake_red_count: int
    master_red_count: int
    unknown_red_count: int
    own_red_count: int
    futile_rerun_count: int
    push_count: int
    # CI running time of each push, oldest first.
    ci_wait_seconds: list[float]
    # None when the pull request's ready-for-review moment or first approval is not observed.
    first_approval_wait_seconds: float | None
    pushes_after_approval: int | None
    # None when the pull request never entered the merge queue.
    queue_seconds: float | None
    # Gate attempts with a failed workflow run. A failed run of a check the queue does not require
    # leaves the pull request queued, so this is an upper bound on queue removals, not a count of them.
    kickout_count: int | None


@dataclass(frozen=True)
class PullRequestFrictionDetail:
    available: bool
    window_days: int
    # None when the pull request did not merge in the window, or a bot authored it.
    pull_request: PullRequestFrictionBreakdown | None


@dataclass(frozen=True)
class AuthorFrictionList:
    # False when the team has no per-PR friction view yet (it needs runs, jobs and pull requests synced).
    available: bool
    window_days: int
    # Authors scored in the repository. A team list keeps their ranks, so this is the ranks' denominator.
    ranked_author_count: int
    github_team: str | None
    has_membership_data: bool
    items: list[AuthorFriction]
    # Every team above the floor of scored members, most friction first.
    teams: list[TeamFriction] = field(default_factory=list)


@dataclass(frozen=True)
class DeliveryComparison:
    """How long an author's pull requests take from ready to merged, next to their team's and the
    repository's. The team is never a ranking: the read holds one author and that author's own teams."""

    author: str
    has_membership_data: bool
    review_data_available: bool
    ready_data_available: bool
    team_basis: ComparisonTeamBasis
    author_medians: ReadyToMergeMedians
    # Sorted by slug; empty for the NO_TEAM basis.
    teams: list[TeamReadyToMergeMedians]
    repo_medians: ReadyToMergeMedians
    # The pull request in focus, when it merged in the window.
    pull_request: PullRequestReadyToMerge | None


class PRTimelineSegmentKind(LabeledStrEnum):
    """What a pull request was waiting on during one stretch of its timeline. The red variants name
    what turned the check green, which is evidence about the cause, not proof of it.
    ``logic/pr_timeline.py`` defines the precedence."""

    DRAFT = "draft"
    WAITING_FOR_REVIEW = "waiting_for_review"
    CHANGES_REQUESTED = "changes_requested"
    APPROVED_NOT_ENQUEUED = "approved_not_enqueued"
    # Review state without review data: the stretch is neither CI nor the queue, but who it waits on
    # is unknown.
    REVIEW_STATE_UNKNOWN = "review_state_unknown"
    CI_RUNNING = "ci_running", "CI Running"
    RED_PASSED_ON_RERUN = "red_passed_on_rerun"
    RED_MASTER_BROKEN = "red_master_broken"
    RED_FIXED_BY_PUSH = "red_fixed_by_push"
    RED_NOT_PROVABLE = "red_not_provable"
    MERGE_QUEUE = "merge_queue"
    OUT_OF_MERGE_QUEUE = "out_of_merge_queue"


@dataclass(frozen=True)
class PRTimelineSegment:
    kind: PRTimelineSegmentKind
    started_at: datetime
    ended_at: datetime


@dataclass(frozen=True)
class PRTimelineRedTime:
    kind: PRTimelineSegmentKind
    seconds_per_merged_pr: float


@dataclass(frozen=True)
class PRTimelinePush:
    head_sha: str
    # When the commit's first workflow run was created, which is when the commit arrived.
    pushed_at: datetime


@dataclass(frozen=True)
class PRTimeline:
    """One pull request's delivery timeline, from the moment it was ready for review (or opened,
    for a draft) to its merge, its close, or now, as consecutive segments with no gaps."""

    number: int
    title: str
    author: Author
    repo: RepoRef
    state: PRState
    is_draft: bool
    created_at: datetime
    # Where the segments start: the last ready_for_review before the end, else created_at.
    started_at: datetime
    merged_at: datetime | None
    # Distinct head commits that triggered CI, oldest first, merge-queue gate runs excluded.
    pushes: list[PRTimelinePush]
    estimated_cost_usd: float | None
    billable_minutes: float | None
    segments: list[PRTimelineSegment]


@dataclass(frozen=True)
class PullRequestTimelines:
    """The pull requests in one scope on a shared clock. An author or team scope lists every PR
    still open plus every PR merged in the window (closed-unmerged PRs are not listed); a pull
    request scope returns that one PR whatever its state. Capped at ``limit`` with ``truncated``."""

    scope_kind: DeliveryScopeKind
    # The author login, the GitHub team slug, or "owner/name#number".
    scope: str
    # A team scope needs the membership table; without it the scope matches no pull requests.
    has_membership_data: bool
    review_data_available: bool
    jobs_available: bool
    # True when the Trunk merge-queue table is synced, so an open PR out of the queue is visible.
    merge_queue_state_available: bool
    # The "now" every open PR's last segment ends at.
    generated_at: datetime
    merged_pr_count: int
    red_seconds_per_merged_pr: list[PRTimelineRedTime]
    items: list[PRTimeline]
    truncated: bool
    limit: int
