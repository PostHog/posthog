/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
export interface WizardScanSignalApi {
    /**
     * Where the wizard found the tool, such as `npm`, `pypi`, `env_key` or `script_host`.
     * @maxLength 32
     */
    source: string
    /**
     * The package name, `.env` key name or script host that matched. Never a `.env` value.
     * @maxLength 255
     */
    name: string
    /**
     * Path of the file the signal came from, relative to the scanned directory.
     * @maxLength 512
     * @nullable
     */
    file?: string | null
}

export interface WizardScanToolApi {
    /**
     * The tool's kind in the wizard tool catalog, such as `Stripe` or `Amplitude`.
     * @maxLength 64
     */
    kind: string
    /**
     * The signals that matched this tool.
     * @maxItems 50
     */
    signals: WizardScanSignalApi[]
    /**
     * Path of the project that uses the tool, from the workspace root. `.` is that root.
     * @maxLength 512
     * @nullable
     */
    project?: string | null
}

/**
 * * `monorepo` - monorepo
 * * `single` - single
 */
export type WizardRepoTypeEnumApi = (typeof WizardRepoTypeEnumApi)[keyof typeof WizardRepoTypeEnumApi]

export const WizardRepoTypeEnumApi = {
    Monorepo: 'monorepo',
    Single: 'single',
} as const

/**
 * * `static` - static
 * * `decisions` - decisions
 * * `agentic` - agentic
 * * `person` - person
 */
export type WizardProjectTraitSourceEnumApi =
    (typeof WizardProjectTraitSourceEnumApi)[keyof typeof WizardProjectTraitSourceEnumApi]

export const WizardProjectTraitSourceEnumApi = {
    Static: 'static',
    Decisions: 'decisions',
    Agentic: 'agentic',
    Person: 'person',
} as const

export interface WizardProjectTraitSourceAnswerApi {
    /** The trait source: static rules, the Decisions model, an agent, or a person.
     *
     * * `static` - static
     * * `decisions` - decisions
     * * `agentic` - agentic
     * * `person` - person */
    source: WizardProjectTraitSourceEnumApi
    /** The value this source gave the trait. */
    value: unknown
    /**
     * How sure a model source is of its answer, from 0 to 1. Null for the other sources.
     * @minimum 0
     * @maximum 1
     * @nullable
     */
    confidence?: number | null
}

/**
 * The settled value of each trait, an attribute of the project such as `framework`, keyed by trait name.
 */
export type WizardDiscoveredProjectApiTraits = { [key: string]: unknown }

/**
 * The value each trait source gave, keyed by trait name.
 */
export type WizardDiscoveredProjectApiSources = { [key: string]: WizardProjectTraitSourceAnswerApi[] }

export interface WizardDiscoveredProjectApi {
    /**
     * Path of the project, a directory that could be an app, from the repository root. `.` is that root.
     * @maxLength 512
     */
    path: string
    /** The settled value of each trait, an attribute of the project such as `framework`, keyed by trait name. */
    traits: WizardDiscoveredProjectApiTraits
    /** The value each trait source gave, keyed by trait name. */
    sources: WizardDiscoveredProjectApiSources
    /**
     * Names of the traits whose sources disagree.
     * @maxItems 64
     * @items.maxLength 64
     */
    unsettled: string[]
}

export interface WizardProjectOptionApi {
    /**
     * Path of the project, a directory that could be an app, from the repository root. `.` is that root.
     * @maxLength 512
     */
    path: string
    /**
     * The framework the setup agent detected in the project, such as `nextjs`. Null when it found none.
     * @maxLength 64
     * @nullable
     */
    framework?: string | null
    /**
     * Display name of the framework, such as `Next.js`.
     * @maxLength 128
     * @nullable
     */
    framework_name?: string | null
    /** Whether the program can run in this project. */
    eligible: boolean
    /**
     * Why the program cannot run in this project, such as `has-posthog` or `library`. Null for an eligible project.
     * @maxLength 50
     * @nullable
     * @pattern ^[a-z0-9]+(?:-[a-z0-9]+)*$
     */
    exclusion_reason?: string | null
    /** Whether a source named this project the repository's main app. */
    is_main_app: boolean
}

/**
 * * `person` - person
 * * `caller` - caller
 * * `default` - default
 */
export type WizardProjectPickedByEnumApi =
    (typeof WizardProjectPickedByEnumApi)[keyof typeof WizardProjectPickedByEnumApi]

export const WizardProjectPickedByEnumApi = {
    Person: 'person',
    Caller: 'caller',
    Default: 'default',
} as const

export interface WizardProjectDiscoverySelectionApi {
    /**
     * The program whose project selection this is, such as `posthog-integration`.
     * @maxLength 50
     * @pattern ^[a-z0-9]+(?:-[a-z0-9]+)*$
     */
    program_id: string
    /**
     * The options: each project as this program sees it, eligible or not.
     * @maxItems 25
     */
    projects: WizardProjectOptionApi[]
    /**
     * Path of the project the run takes when nobody picks another.
     * @maxLength 512
     */
    default_project: string
    /**
     * Path of the project the run works in.
     * @maxLength 512
     */
    selected_project: string
    /** Who picked the project: `person` in the terminal, `caller` with a flag, or `default` when nobody picked.
     *
     * * `person` - person
     * * `caller` - caller
     * * `default` - default */
    picked_by: WizardProjectPickedByEnumApi
}

export interface WizardProjectDiscoveryApi {
    /** Whether the repository holds several projects or one.
     *
     * * `monorepo` - monorepo
     * * `single` - single */
    repo_type: WizardRepoTypeEnumApi
    /**
     * The workspace tool of a monorepo, such as `turbo` or `pnpm`. Null when there is none.
     * @maxLength 64
     * @nullable
     */
    workspace_tool?: string | null
    /** False when the setup agent could not look at the whole repository, so projects can be missing. */
    complete: boolean
    /**
     * How many projects the setup agent found. This can be more than the number of projects listed.
     * @minimum 0
     * @maximum 100000
     */
    project_count: number
    /**
     * The projects the setup agent found, with their traits.
     * @maxItems 25
     */
    projects: WizardDiscoveredProjectApi[]
    /** The selection: the options, the default and the project picked. Null for a program that picks no project. */
    selection?: WizardProjectDiscoverySelectionApi | null
}

export interface RecordWizardScanRequestApi {
    /**
     * The wizard run that made the scan.
     * @maxLength 255
     */
    session_id: string
    /**
     * The wizard program that scanned, such as `posthog-integration` or `warehouse-source`.
     * @maxLength 50
     */
    program: string
    /**
     * Version of the wizard that made the scan.
     * @maxLength 32
     */
    wizard_version: string
    /**
     * sha256 hex digest that identifies the scanned repository without naming it.
     * @maxLength 64
     * @pattern ^[0-9a-f]{64}$
     */
    workspace_fingerprint: string
    /** When the wizard scanned the codebase. */
    scanned_at: string
    /**
     * Every tool the scan found. An empty list is a scan that found nothing.
     * @maxItems 300
     */
    tools: WizardScanToolApi[]
    /** False when the scan could not read the whole workspace. Tools it did not find are then kept. */
    complete?: boolean
    /** The projects the scan found, their traits, and the project the run works in. */
    discovery?: WizardProjectDiscoveryApi | null
}

export interface WizardScanResultApi {
    /** ID of the stored scan. */
    id: string
    /** False when this session had already reported its scan, so nothing changed. */
    created: boolean
}

export interface WizardDetectedWarehouseSourceApi {
    /** The tool's kind in the wizard tool catalog, such as `Stripe`. */
    kind: string
    /** The data warehouse source type that imports this tool's data, such as `Stripe` or `Postgres`. */
    warehouse_source_type: string
    /** When a wizard scan first found the tool. */
    first_seen_at: string
    /** When a wizard scan last found the tool. */
    last_seen_at: string
}

export interface WizardInstallStartRequestApi {
    /**
     * GitHub repository to set up, in owner/name format. The project's GitHub connection must have access to it.
     * @maxLength 255
     */
    repository: string
    /**
     * Branch to start from and to open the pull request against. Defaults to the repository's default branch.
     * @maxLength 255
     */
    branch?: string
    /**
     * Unique key for this request. A retry with the same key returns the same run instead of starting another.
     * @maxLength 255
     */
    idempotency_key?: string
}

/**
 * * `created` - created
 * * `running` - running
 * * `completed` - completed
 * * `failed` - failed
 * * `cancelled` - cancelled
 */
export type WizardRunStatusEnumApi = (typeof WizardRunStatusEnumApi)[keyof typeof WizardRunStatusEnumApi]

export const WizardRunStatusEnumApi = {
    Created: 'created',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

export interface WizardInstallStartApi {
    /** ID of the setup run. Pass it to the status endpoint. */
    readonly run_id: string
    /** Current lifecycle status of the setup run.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    readonly status: WizardRunStatusEnumApi
    /** PostHog page where the user can follow their setup runs. */
    readonly url: string
}

export interface WizardRunErrorApi {
    /** Error category. */
    readonly type: string
    /** Machine-readable error code. */
    readonly code: string
    /** What happened and how to continue. */
    readonly detail: string
    /**
     * Request field associated with the error, when available.
     * @nullable
     */
    readonly attr: string | null
}

/**
 * * `dispatching` - dispatching
 * * `provisioning` - provisioning
 * * `preparing_workspace` - preparing_workspace
 * * `selecting_project` - selecting_project
 * * `executing_wizard` - executing_wizard
 * * `creating_artifacts` - creating_artifacts
 */
export type WizardRunStageEnumApi = (typeof WizardRunStageEnumApi)[keyof typeof WizardRunStageEnumApi]

export const WizardRunStageEnumApi = {
    Dispatching: 'dispatching',
    Provisioning: 'provisioning',
    PreparingWorkspace: 'preparing_workspace',
    SelectingProject: 'selecting_project',
    ExecutingWizard: 'executing_wizard',
    CreatingArtifacts: 'creating_artifacts',
} as const

/**
 * * `created` - created
 * * `running` - running
 * * `completed` - completed
 * * `failed` - failed
 */
export type WizardTaskStatusEnumApi = (typeof WizardTaskStatusEnumApi)[keyof typeof WizardTaskStatusEnumApi]

export const WizardTaskStatusEnumApi = {
    Created: 'created',
    Running: 'running',
    Completed: 'completed',
    Failed: 'failed',
} as const

export interface WizardInstallTaskApi {
    /** Task the setup agent planned. */
    readonly name: string
    /** Current task status reported by the setup agent.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed */
    readonly status: WizardTaskStatusEnumApi
}

export interface WizardInstallStatusApi {
    /** Lifecycle status of the setup run. created and running mean it is still in progress.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    readonly status: WizardRunStatusEnumApi
    /** Step the setup run is on while it is in progress, or null otherwise.
     *
     * * `dispatching` - dispatching
     * * `provisioning` - provisioning
     * * `preparing_workspace` - preparing_workspace
     * * `selecting_project` - selecting_project
     * * `executing_wizard` - executing_wizard
     * * `creating_artifacts` - creating_artifacts */
    readonly stage: WizardRunStageEnumApi | null
    /**
     * Machine-readable failure reason, or null if the run has not failed.
     * @nullable
     */
    readonly error_code: string | null
    /**
     * Failure explanation, or null if the run has not failed.
     * @nullable
     */
    readonly error_message: string | null
    /**
     * Pull request with the setup changes, or null until the run opens one.
     * @nullable
     */
    readonly pull_request_url: string | null
    /** Tasks the setup agent planned, in order. */
    readonly tasks: readonly WizardInstallTaskApi[]
    /** What happens next, in a sentence to relay to the user. */
    readonly next_step: string
}

/**
 * * `local` - local
 * * `cloud` - cloud
 */
export type RunEnvironmentEnumApi = (typeof RunEnvironmentEnumApi)[keyof typeof RunEnvironmentEnumApi]

export const RunEnvironmentEnumApi = {
    Local: 'local',
    Cloud: 'cloud',
} as const

export interface WizardProgramApi {
    /** Stable identifier used to select the program. */
    readonly id: string
    /** Display name of the program. */
    readonly name: string
    /** What the program does. */
    readonly description: string
    /** Exact Wizard package version used by the program. */
    readonly wizard_version: string
    /** Wizard CLI arguments used to start the program. */
    readonly command: readonly string[]
    /** Labels that categorize the program. */
    readonly tags: readonly string[]
    /** Programs that should run before this program. */
    readonly required_programs: readonly string[]
    /** Environments where the program can run. */
    readonly supported_environments: readonly RunEnvironmentEnumApi[]
}

export interface PaginatedWizardProgramListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: WizardProgramApi[]
}

export interface WizardRunCreatorApi {
    /** Unique ID of the user who created the Wizard run. */
    readonly id: number
    /** First name of the user who created the Wizard run. */
    readonly first_name: string
    /** Last name of the user who created the Wizard run. */
    readonly last_name: string
    /** Email address of the user who created the Wizard run. */
    readonly email: string
}

/**
 * Selects a folder on the user's machine as the workspace.
 */
export type LocalFolderWorkspaceApiType = (typeof LocalFolderWorkspaceApiType)[keyof typeof LocalFolderWorkspaceApiType]

export const LocalFolderWorkspaceApiType = {
    LocalFolder: 'local_folder',
} as const

export interface LocalFolderWorkspaceApi {
    /** Selects a folder on the user's machine as the workspace. */
    type: LocalFolderWorkspaceApiType
    /**
     * Name of the project in the local folder.
     * @maxLength 255
     */
    project_name: string
}

/**
 * Selects a GitHub repository as the workspace.
 */
export type GitRepositoryWorkspaceApiType =
    (typeof GitRepositoryWorkspaceApiType)[keyof typeof GitRepositoryWorkspaceApiType]

export const GitRepositoryWorkspaceApiType = {
    GitRepository: 'git_repository',
} as const

export interface GitRepositoryWorkspaceApi {
    /** Selects a GitHub repository as the workspace. */
    type: GitRepositoryWorkspaceApiType
    /**
     * GitHub repository in owner/name format.
     * @maxLength 255
     */
    repository: string
}

export type WizardWorkspaceApi = LocalFolderWorkspaceApi | GitRepositoryWorkspaceApi

export interface WizardRunProjectOptionApi {
    /** Path of the project, a directory that could be an app, from the repository root. `.` is that root. */
    readonly path: string
    /**
     * Framework the setup agent detected, or null.
     * @nullable
     */
    readonly framework: string | null
    /**
     * Display name of that framework, or null.
     * @nullable
     */
    readonly framework_name: string | null
    /** Whether the program can run in this project. */
    readonly eligible: boolean
    /** Whether a person can pick this project although the program is not known to run in it. */
    readonly pickable: boolean
    /**
     * Why the project is not eligible, as a code. Null when eligible.
     * @nullable
     */
    readonly exclusion_reason: string | null
    /**
     * Why the project is not eligible, in words. Null when eligible.
     * @nullable
     */
    readonly exclusion_label: string | null
    /** Whether the setup agent ranked this project as the main app. */
    readonly is_main_app: boolean
    /** Whether the run started in this project. For a cloud run it is the repository root. */
    readonly is_run_project: boolean
}

/**
 * * `person` - person
 * * `default` - default
 */
export type WizardRunProjectPickedByEnumApi =
    (typeof WizardRunProjectPickedByEnumApi)[keyof typeof WizardRunProjectPickedByEnumApi]

export const WizardRunProjectPickedByEnumApi = {
    Person: 'person',
    Default: 'default',
} as const

export interface WizardRunProjectSelectionApi {
    /** Program the options were worked out for. */
    readonly program_id: string
    /** The options: each project the setup agent found, as this program sees it. At most 25. */
    readonly projects: readonly WizardRunProjectOptionApi[]
    /**
     * Project the run takes when nobody picks one.
     * @nullable
     */
    readonly default_project: string | null
    /**
     * Project the run works in. Null until that is settled.
     * @nullable
     */
    readonly selected_project: string | null
    /** Who picked the project: `person` in PostHog, or `default` when nobody picked.
     *
     * * `person` - person
     * * `default` - default */
    readonly picked_by: WizardRunProjectPickedByEnumApi | null
    /**
     * When the run stops waiting for a pick. Null when the run is not waiting.
     * @nullable
     */
    readonly expires_at: string | null
    /**
     * Why the run has nothing to set up, as a code. Null when the run has a project.
     * @nullable
     */
    readonly nothing_to_set_up_reason: string | null
    /**
     * Why the run has nothing to set up, in words. Null when the run has a project.
     * @nullable
     */
    readonly nothing_to_set_up_message: string | null
}

export interface WizardRunApi {
    /** Unique ID of the Wizard run. */
    readonly id: string
    /** Project that owns the Wizard run. */
    readonly team_id: number
    /**
     * User who created the Wizard run, or null if that user no longer exists.
     * @nullable
     */
    readonly created_by_id: number | null
    /** User who created the Wizard run, or null if that user no longer exists. */
    readonly created_by: WizardRunCreatorApi | null
    /** Where the setup agent runs.
     *
     * * `local` - local
     * * `cloud` - cloud */
    readonly environment: RunEnvironmentEnumApi
    /** Project that the setup agent works on. */
    readonly workspace: WizardWorkspaceApi
    /** Registry program selected for this run. */
    readonly program: WizardProgramApi
    /** Current lifecycle status of the Wizard run.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    readonly status: WizardRunStatusEnumApi
    /**
     * Machine-readable failure reason, or null if the run has not failed.
     * @nullable
     */
    readonly error_code: string | null
    /**
     * Safe failure explanation, or null if the run has not failed.
     * @nullable
     */
    readonly error_message: string | null
    /** Current cloud worker stage, or null outside active cloud execution.
     *
     * * `dispatching` - dispatching
     * * `provisioning` - provisioning
     * * `preparing_workspace` - preparing_workspace
     * * `selecting_project` - selecting_project
     * * `executing_wizard` - executing_wizard
     * * `creating_artifacts` - creating_artifacts */
    readonly stage: WizardRunStageEnumApi | null
    /** When the Wizard run was created. */
    readonly created_at: string
    /**
     * When the run last changed.
     * @nullable
     */
    readonly updated_at: string | null
    /**
     * When execution started, or null while queued.
     * @nullable
     */
    readonly started_at: string | null
    /**
     * When execution reached a terminal status, or null while active.
     * @nullable
     */
    readonly finished_at: string | null
    /**
     * Cloud execution deadline, or null for local runs.
     * @nullable
     */
    readonly deadline_at: string | null
    /** The selection: the options the run's creator can pick from, the default, and the project picked. Null when the run asks nothing. */
    readonly project_selection: WizardRunProjectSelectionApi | null
}

export interface PaginatedWizardRunListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: WizardRunApi[]
}

export interface WizardRunCreateRequestApi {
    /**
     * Registry program to run.
     * @pattern ^[a-z0-9]+(?:-[a-z0-9]+)*$
     */
    program_id: string
    /** Where the setup agent runs.
     *
     * * `local` - local
     * * `cloud` - cloud */
    environment: RunEnvironmentEnumApi
    /** Project that the setup agent works on. */
    workspace: WizardWorkspaceApi
    /**
     * Unique key that makes cloud run creation safe to retry.
     * @maxLength 255
     */
    idempotency_key?: string
    /** Wizard package version to run. Defaults to the backend pin and accepts latest explicitly. */
    wizard_version?: string
}

/**
 * * `completed` - completed
 * * `failed` - failed
 * * `cancelled` - cancelled
 */
export type WizardRunStatusUpdateRequestStatusEnumApi =
    (typeof WizardRunStatusUpdateRequestStatusEnumApi)[keyof typeof WizardRunStatusUpdateRequestStatusEnumApi]

export const WizardRunStatusUpdateRequestStatusEnumApi = {
    Completed: 'completed',
    Failed: 'failed',
    Cancelled: 'cancelled',
} as const

export interface PatchedWizardRunStatusUpdateRequestApi {
    /** New terminal status for the Wizard run.
     *
     * * `completed` - completed
     * * `failed` - failed
     * * `cancelled` - cancelled */
    status?: WizardRunStatusUpdateRequestStatusEnumApi
    /**
     * Machine-readable reason the Wizard run failed.
     * @maxLength 50
     * @nullable
     */
    error_code?: string | null
}

/**
 * Format of the changes produced by the run.
 *
 * * `git_diff` - git_diff
 */
export type WizardRunGitDiffArtifactApiArtifactType =
    (typeof WizardRunGitDiffArtifactApiArtifactType)[keyof typeof WizardRunGitDiffArtifactApiArtifactType]

export const WizardRunGitDiffArtifactApiArtifactType = {
    GitDiff: 'git_diff',
} as const

export interface WizardRunGitDiffArtifactApi {
    /** Unique ID of the run artifact. */
    readonly id: string
    /** Project that owns the run artifact. */
    readonly team_id: number
    /** Wizard run that produced the artifact. */
    readonly run_id: string
    /** Format of the changes produced by the run.
     *
     * * `git_diff` - git_diff */
    readonly artifact_type: WizardRunGitDiffArtifactApiArtifactType
    /** Stored artifact size in bytes. */
    readonly size_bytes: number
    /** SHA-256 hash of the stored artifact content. */
    readonly content_hash: string
    /**
     * Number of added lines in the diff.
     * @nullable
     */
    readonly additions: number | null
    /**
     * Number of removed lines in the diff.
     * @nullable
     */
    readonly removals: number | null
    /** Time when the artifact was stored. */
    readonly created_at: string
}

/**
 * Format of the changes produced by the run.
 *
 * * `pull_request` - pull_request
 */
export type WizardRunPullRequestArtifactApiArtifactType =
    (typeof WizardRunPullRequestArtifactApiArtifactType)[keyof typeof WizardRunPullRequestArtifactApiArtifactType]

export const WizardRunPullRequestArtifactApiArtifactType = {
    PullRequest: 'pull_request',
} as const

/**
 * * `open` - open
 * * `draft` - draft
 * * `merged` - merged
 * * `closed` - closed
 */
export type WizardPullRequestStateEnumApi =
    (typeof WizardPullRequestStateEnumApi)[keyof typeof WizardPullRequestStateEnumApi]

export const WizardPullRequestStateEnumApi = {
    Open: 'open',
    Draft: 'draft',
    Merged: 'merged',
    Closed: 'closed',
} as const

export interface WizardRunPullRequestArtifactApi {
    /** Unique ID of the run artifact. */
    readonly id: string
    /** Project that owns the run artifact. */
    readonly team_id: number
    /** Wizard run that produced the artifact. */
    readonly run_id: string
    /** Format of the changes produced by the run.
     *
     * * `pull_request` - pull_request */
    readonly artifact_type: WizardRunPullRequestArtifactApiArtifactType
    /** GitHub URL of the pull request. */
    readonly url: string
    /** Repository-local pull request number. */
    readonly number: number
    /** GitHub repository in owner/name format. */
    readonly repository: string
    /** Branch containing the setup agent's changes. */
    readonly head_branch: string
    /** Branch that the pull request targets. */
    readonly base_branch: string
    /** Time when the artifact was stored. */
    readonly created_at: string
    /** Last known state of the pull request on GitHub. Null when no state has been recorded.
     *
     * * `open` - open
     * * `draft` - draft
     * * `merged` - merged
     * * `closed` - closed */
    readonly state: WizardPullRequestStateEnumApi | null
    /**
     * Time when the pull request was merged, if it was.
     * @nullable
     */
    readonly merged_at: string | null
    /**
     * Time when the pull request was closed or merged. Null while it is open.
     * @nullable
     */
    readonly closed_at: string | null
}

export type WizardRunArtifactApi = WizardRunGitDiffArtifactApi | WizardRunPullRequestArtifactApi

export interface PaginatedWizardRunArtifactListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: WizardRunArtifactApi[]
}

export interface WizardRunProjectPickRequestApi {
    /**
     * Path of the project to work in, as one of the selection's options gives it.
     * @maxLength 512
     */
    project: string
}

export interface WizardRunTaskApi {
    /** Task name, unique within this run. */
    readonly name: string
    /** Current task status reported by the setup agent.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed */
    readonly status: WizardTaskStatusEnumApi
    /** When the server first received this task. */
    readonly created_at: string
    /**
     * When the server first observed this task running.
     * @nullable
     */
    readonly started_at: string | null
    /**
     * When the server first observed this task completed.
     * @nullable
     */
    readonly completed_at: string | null
    /**
     * When the server first observed this task failed.
     * @nullable
     */
    readonly failed_at: string | null
    /**
     * Task failure explanation, or null when none is available.
     * @nullable
     */
    readonly error_message: string | null
}

export interface WizardRunTaskListApi {
    /** Complete task list in snapshot order. */
    readonly tasks: readonly WizardRunTaskApi[]
}

export interface UpdateWizardRunTaskApi {
    /**
     * Task name, unique within this run and stable across snapshots.
     * @maxLength 255
     */
    name: string
    /** Current task status reported by the setup agent.
     *
     * * `created` - created
     * * `running` - running
     * * `completed` - completed
     * * `failed` - failed */
    status: WizardTaskStatusEnumApi
}

export interface UpdateWizardRunTaskListApi {
    /** Complete task snapshot. An empty list clears the run's tasks. */
    tasks: UpdateWizardRunTaskApi[]
}

/**
 * The in-flight `wizard_ask` question. Typed rather than a free-form dict so the shape the
 * widget renders is enforced at the edge instead of trusted from the producer.
 */
export interface PendingInputApi {
    /**
     * Identifier the wizard mints for this question. Changes when a new question is asked.
     * @maxLength 255
     */
    id: string
    /** UTC timestamp when the wizard asked. Defaults to the session's update time when absent. */
    asked_at?: string
    /**
     * How many questions this single ask covers.
     * @minimum 1
     * @maximum 100
     */
    question_count?: number
    /** Whether the answer is a secret. Sensitive questions never carry prompt text. */
    sensitive?: boolean
    /**
     * The question text shown to the user. Always empty for sensitive questions.
     * @maxItems 10
     * @items.maxLength 2000
     */
    prompts?: string[]
}

/**
 * * `idle` - IDLE
 * * `running` - RUNNING
 * * `completed` - COMPLETED
 * * `error` - ERROR
 */
export type RunPhaseEnumApi = (typeof RunPhaseEnumApi)[keyof typeof RunPhaseEnumApi]

export const RunPhaseEnumApi = {
    Idle: 'idle',
    Running: 'running',
    Completed: 'completed',
    Error: 'error',
} as const

/**
 * * `pending` - PENDING
 * * `in_progress` - IN_PROGRESS
 * * `completed` - COMPLETED
 * * `failed` - FAILED
 * * `canceled` - CANCELED
 */
export type WizardTaskDTOStatusEnumApi = (typeof WizardTaskDTOStatusEnumApi)[keyof typeof WizardTaskDTOStatusEnumApi]

export const WizardTaskDTOStatusEnumApi = {
    Pending: 'pending',
    InProgress: 'in_progress',
    Completed: 'completed',
    Failed: 'failed',
    Canceled: 'canceled',
} as const

export interface WizardTaskDTOApi {
    id: string
    title: string
    status: WizardTaskDTOStatusEnumApi
}

export interface WizardSessionUserDTOApi {
    id: number
    first_name: string
    email: string
}

/**
 * @nullable
 */
export type WizardSessionDTOApiEventPlan = { [key: string]: unknown } | null

/**
 * @nullable
 */
export type WizardSessionDTOApiError = { [key: string]: unknown } | null

/**
 * Output: serialises a WizardSessionDTO returned by the facade.
 */
export interface WizardSessionDTOApi {
    /** The question the wizard is currently blocked on, or null when nothing is pending. */
    pending_input: PendingInputApi | null
    session_id: string
    team_id: number
    workflow_id: string
    skill_id: string
    started_at: string
    run_phase: RunPhaseEnumApi
    tasks: WizardTaskDTOApi[]
    /** @nullable */
    event_plan: WizardSessionDTOApiEventPlan
    /** @nullable */
    error: WizardSessionDTOApiError
    /**
     * Markdown handoff doc the wizard produced for this run (its setup report), or null while the run hasn't written one.
     * @nullable
     */
    handoff_text: string | null
    /** The user who initiated this wizard run (null for runs created before attribution existed). */
    created_by: WizardSessionUserDTOApi | null
    created_at: string
    updated_at: string
    is_stale: boolean
}

export interface PaginatedWizardSessionDTOListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: WizardSessionDTOApi[]
}

/**
 * Optional structured plan of events the wizard intends to instrument. Schema is workflow-specific.
 * @nullable
 */
export type UpsertWizardSessionRequestApiEventPlan = { [key: string]: unknown } | null

/**
 * Populated when run_phase='error'. Shape: { type: string, message: string }.
 * @nullable
 */
export type UpsertWizardSessionRequestApiError = { [key: string]: unknown } | null

/**
 * Input: validates the JSON the wizard CLI posts. team_id is derived from URL.
 */
export interface UpsertWizardSessionRequestApi {
    /** Populated while the wizard is blocked on a question in the terminal. Null/absent means no input is pending; a push without it clears the previous prompt. */
    pending_input?: PendingInputApi | null
    /**
     * Markdown handoff doc for the run (the wizard's setup report). Send it once the run has produced one; omitting it on later pushes keeps the stored value.
     * @maxLength 65536
     * @nullable
     */
    handoff_text?: string | null
    /**
     * Stable identifier the wizard mints for this run (format: '{workflow_id}-{skill_id}-{started_at_iso}'). Reposting with the same session_id upserts the existing row.
     * @maxLength 255
     */
    session_id: string
    /**
     * High-level workflow being run, e.g. 'onboarding', 'migration', 'audit'.
     * @maxLength 255
     */
    workflow_id: string
    /**
     * Specific skill within the workflow, e.g. 'nextjs', 'django', 'laravel'.
     * @maxLength 255
     */
    skill_id: string
    /** UTC timestamp when the wizard started this run. Matches the timestamp encoded in session_id. */
    started_at: string
    /** Lifecycle stage of the wizard run.
     *
     * * `idle` - IDLE
     * * `running` - RUNNING
     * * `completed` - COMPLETED
     * * `error` - ERROR */
    run_phase: RunPhaseEnumApi
    tasks: WizardTaskDTOApi[]
    /**
     * Optional structured plan of events the wizard intends to instrument. Schema is workflow-specific.
     * @nullable
     */
    event_plan?: UpsertWizardSessionRequestApiEventPlan
    /**
     * Populated when run_phase='error'. Shape: { type: string, message: string }.
     * @nullable
     */
    error?: UpsertWizardSessionRequestApiError
}

/**
 * * `Redshift` - Redshift
 * * `Snowflake` - Snowflake
 * * `BigQuery` - BigQuery
 * * `Postgres` - Postgres
 * * `Databricks` - Databricks
 * * `AzureBlob` - Azure Blob
 * * `S3` - S3
 * * `MotherDuck` - MotherDuck
 */
export type UserCreatableDestinationTypeEnumApi =
    (typeof UserCreatableDestinationTypeEnumApi)[keyof typeof UserCreatableDestinationTypeEnumApi]

export const UserCreatableDestinationTypeEnumApi = {
    Redshift: 'Redshift',
    Snowflake: 'Snowflake',
    BigQuery: 'BigQuery',
    Postgres: 'Postgres',
    Databricks: 'Databricks',
    AzureBlob: 'AzureBlob',
    S3: 'S3',
    MotherDuck: 'MotherDuck',
} as const

/**
 * * `in-cli` - In the terminal
 * * `deep-link` - In the app
 */
export type WizardSetupModeEnumApi = (typeof WizardSetupModeEnumApi)[keyof typeof WizardSetupModeEnumApi]

export const WizardSetupModeEnumApi = {
    InCli: 'in-cli',
    DeepLink: 'deep-link',
} as const

/**
 * Package names keyed by ecosystem, such as `npm`, `pypi` or `maven`.
 */
export type WizardCatalogToolSignalsApiPackages = { [key: string]: string[] }

export interface WizardCatalogToolSignalsApi {
    /** Anchored regexes matched against `.env` key names. Values are never read. */
    env_key_patterns: string[]
    /** Hosts matched against script URLs. A host also matches its subdomains. */
    script_hosts: string[]
    /** Package names keyed by ecosystem, such as `npm`, `pypi` or `maven`. */
    packages: WizardCatalogToolSignalsApiPackages
}

export interface WizardCatalogToolApi {
    /** Unique tool identifier, such as `Stripe` or `Hotjar`. */
    kind: string
    /** Human-readable tool name. */
    label: string
    /**
     * Data warehouse source type the tool imports as, or null for a tool with no warehouse source.
     * @nullable
     */
    warehouse_source_type: string | null
    /** Warehouse destination PostHog can send data to when the tool is that warehouse, or null for any other tool.
     *
     * * `Redshift` - Redshift
     * * `Snowflake` - Snowflake
     * * `BigQuery` - BigQuery
     * * `Postgres` - Postgres
     * * `Databricks` - Databricks
     * * `AzureBlob` - Azure Blob
     * * `S3` - S3
     * * `MotherDuck` - MotherDuck */
    warehouse_destination_type: UserCreatableDestinationTypeEnumApi | null
    /** How the wizard sets up the source: in the terminal or in the app. Null for a tool with no warehouse source.
     *
     * * `in-cli` - In the terminal
     * * `deep-link` - In the app */
    wizard_setup_mode: WizardSetupModeEnumApi | null
    /** PostHog products this tool is an alternative to. */
    alternative_to: string[]
    /** Kinds that reach the same data through a more specific source. When one of them also matches, the wizard drops this tool. */
    superseded_by: string[]
    /** How the wizard detects the tool in a codebase. */
    signals: WizardCatalogToolSignalsApi
}

export interface WizardToolCatalogApi {
    /** Bumped when the shape changes in a way an older wizard cannot read. */
    schema_version: number
    /** Every tool the wizard can detect. */
    tools: WizardCatalogToolApi[]
}

/**
 * * `git_diff` - git_diff
 */
export type WizardRunGitDiffArtifactArtifactTypeEnumApi =
    (typeof WizardRunGitDiffArtifactArtifactTypeEnumApi)[keyof typeof WizardRunGitDiffArtifactArtifactTypeEnumApi]

export const WizardRunGitDiffArtifactArtifactTypeEnumApi = {
    GitDiff: 'git_diff',
} as const

/**
 * * `pull_request` - pull_request
 */
export type WizardRunPullRequestArtifactArtifactTypeEnumApi =
    (typeof WizardRunPullRequestArtifactArtifactTypeEnumApi)[keyof typeof WizardRunPullRequestArtifactArtifactTypeEnumApi]

export const WizardRunPullRequestArtifactArtifactTypeEnumApi = {
    PullRequest: 'pull_request',
} as const

export type WizardDiscoveryDetectedSourcesRetrieveParams = {
    /**
     * Only return sources a scan found at or after this time, such as the start of a wizard run.
     */
    seen_since?: string
}

export type WizardRegistryListParams = {
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type WizardRunsListParams = {
    /**
     * Only return runs created after this timestamp.
     */
    created_after?: string
    /**
     * Only return runs created by this user.
     */
    created_by_id?: number
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
    /**
     * Filter by one or more comma-separated run statuses.
     */
    status?: WizardRunsListStatusItem[]
}

export type WizardRunsListStatusItem = (typeof WizardRunsListStatusItem)[keyof typeof WizardRunsListStatusItem]

export const WizardRunsListStatusItem = {
    Cancelled: 'cancelled',
    Completed: 'completed',
    Created: 'created',
    Failed: 'failed',
    Running: 'running',
} as const

export type WizardRunsArtifactsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 100
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type WizardSessionsListParams = {
    /**
     * Maximum number of sessions to return.
     * @minimum 1
     * @maximum 200
     */
    limit?: number
    /**
     * Number of sessions to skip.
     * @minimum 0
     */
    offset?: number
    /**
     * Return sessions for this skill only.
     */
    skill_id?: string
    /**
     * Return sessions for this workflow only.
     * @minLength 1
     */
    workflow_id?: string
}

export type WizardSessionsLatestRetrieveParams = {
    /**
     * Optional skill within the workflow.
     */
    skill_id?: string
    /**
     * Workflow to inspect.
     * @minLength 1
     */
    workflow_id: string
}

export type WizardSessionsStreamRetrieveParams = {
    /**
     * Optional skill within the workflow.
     */
    skill_id?: string
    /**
     * Workflow to inspect.
     * @minLength 1
     */
    workflow_id: string
}
