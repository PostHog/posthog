"""
Contract types for wizard.

Frozen dataclasses that define what this product exposes.
No Django imports. Used by facade as inputs/outputs.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from pydantic import JsonValue

from posthog.dataclasses import frozen

from .enums import (
    WizardAppPickedBy,
    WizardAppTraitSource,
    WizardPullRequestState,
    WizardRepoType,
    WizardRunArtifactType,
    WizardRunEnvironment,
    WizardRunStage,
    WizardRunStatus,
    WizardSessionRunPhase,
    WizardSessionTaskStatus,
    WizardTaskStatus,
)

STALE_AFTER = timedelta(minutes=10)


@dataclass(frozen=True)
class WizardTaskDTO:
    id: str
    title: str
    status: WizardSessionTaskStatus


@dataclass(frozen=True)
class WizardSessionUserDTO:
    id: int
    first_name: str
    email: str


@dataclass(frozen=True)
class WizardSessionDTO:
    session_id: str
    team_id: int
    workflow_id: str
    skill_id: str
    started_at: datetime
    run_phase: WizardSessionRunPhase
    tasks: tuple[WizardTaskDTO, ...]
    event_plan: dict[str, Any] | None
    error: dict[str, Any] | None
    pending_input: dict[str, Any] | None
    handoff_text: str | None
    created_by: WizardSessionUserDTO | None
    created_at: datetime
    updated_at: datetime
    is_stale: bool


@dataclass(frozen=True)
class UpsertWizardSessionRequest:
    """What the wizard CLI POSTs. team_id is derived from the URL, not the body."""

    session_id: str
    workflow_id: str
    skill_id: str
    started_at: datetime
    run_phase: WizardSessionRunPhase
    tasks: tuple[WizardTaskDTO, ...]
    event_plan: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    pending_input: dict[str, Any] | None = None
    handoff_text: str | None = None


@dataclass(frozen=True)
class UpsertWizardSessionInput:
    team_id: int
    session_id: str
    workflow_id: str
    skill_id: str
    started_at: datetime
    run_phase: WizardSessionRunPhase
    tasks: tuple[WizardTaskDTO, ...]
    event_plan: dict[str, Any] | None
    error: dict[str, Any] | None
    pending_input: dict[str, Any] | None
    handoff_text: str | None = None
    # Set on create only, never overwritten on later pushes for the same run.
    created_by_id: int | None = None


class WizardSessionOwnershipError(Exception):
    pass


@frozen
class LocalFolderWorkspace:
    project_name: str
    type: Literal["local_folder"] = "local_folder"


@frozen
class GitRepositoryWorkspace:
    repository: str
    # None means the repository's default branch.
    branch: str | None = None
    type: Literal["git_repository"] = "git_repository"


type WizardWorkspace = LocalFolderWorkspace | GitRepositoryWorkspace


@frozen
class WizardProgram:
    id: str
    name: str
    description: str
    wizard_version: str
    command: tuple[str, ...]
    tags: tuple[str, ...]
    required_programs: tuple[str, ...]
    supported_environments: tuple[WizardRunEnvironment, ...]
    # None means cloud runs follow the latest context-mill release.
    context_mill_version: str | None = None


@frozen
class WizardRegistry:
    programs: tuple[WizardProgram, ...]
    version: Literal[1] = 1


@frozen
class CreateWizardRunInput:
    team_id: int
    created_by_id: int
    environment: WizardRunEnvironment
    workspace: WizardWorkspace
    program_id: str
    wizard_version: str | None = None
    idempotency_key: str | None = None
    # Settle on the default app without waiting for a pick, for callers that have no way to pick.
    takes_default_app: bool = False


@frozen
class StartWizardInstallInput:
    """
    Starts the PostHog setup program in the cloud on a GitHub repository of the project.
    """

    team_id: int
    created_by_id: int
    repository: str
    branch: str | None = None
    idempotency_key: str | None = None


@frozen
class WizardRunCreationResult:
    run: "WizardRunDTO"
    created: bool


@frozen
class WizardRunCreatorDTO:
    id: int
    first_name: str
    last_name: str
    email: str


@frozen
class UpdateWizardRunTaskInput:
    """
    Payload used to update a single task of a WizardRun.
    """

    title: str
    status: WizardTaskStatus


@frozen
class UpdateWizardRunTaskListInput:
    """
    Payload used to update the list of tasks of a WizardRun.

    The Wizard's LLM generates and updates the task list, as a snaphost.
    This is why the input shape doesn't have timestamps. Those will computed
    server-side.
    """

    tasks: tuple[UpdateWizardRunTaskInput, ...]


@frozen
class WizardRunTaskDTO:
    """
    A single task of a WizardRun.

    Note: the datetimes are computed server-side,
          since the Wizard only sends the current list's snapshot.
          This is why it is only shown to the user.
    """

    title: str
    status: WizardTaskStatus
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    failed_at: datetime | None
    error_message: str | None


# App discovery: what the wizard finds in a repository before it changes anything.
#
# - App: a directory in a repository that the wizard could set up, such as `apps/web`. `.` is the repository root.
#   The wizard calls it a project; PostHog says app, since a PostHog project is a team.
# - Trait: one attribute of an app, such as its framework, its architecture, whether it is a microservice,
#   or its industry. The wizard names the traits. PostHog stores them without reading the names.
# - Trait source: where the wizard got a trait's value, such as static rules or a model.
# - Option: an app as one program sees it: whether the program can run there, and why not.
# - Selection: the options one program offers, the default, and the app picked.
# - Discovery: all of the above for one run: the apps with their traits, and the selection.


@frozen
class WizardAppTraitSourceAnswer:
    """The value one trait source gave one trait of an app."""

    source: WizardAppTraitSource
    # Any JSON value: the wizard owns the trait names and the type of each trait.
    value: JsonValue
    # How sure a model source is, from 0 to 1. None for the other sources.
    confidence: float | None = None


@frozen
class WizardDiscoveredApp:
    """One app the wizard found, with its traits."""

    # Path from the repository root. "." is that root.
    path: str
    # The settled value of each trait, keyed by trait name.
    traits: dict[str, JsonValue]
    # What each trait source said, keyed by trait name.
    sources: dict[str, tuple[WizardAppTraitSourceAnswer, ...]]
    # Names of the traits whose sources disagree.
    unsettled: tuple[str, ...]


@frozen
class WizardAppOption:
    """One app as one program sees it: whether the program can run there, and why not."""

    path: str
    framework: str | None
    framework_name: str | None
    eligible: bool
    # Null when the app is eligible.
    exclusion_reason: str | None
    is_main_app: bool


@frozen
class WizardAppDiscoverySelection:
    """
    The options one program offered, its default, and the app the run worked in.

    A settled record of any run, from the terminal or the cloud, kept in the scan's discovery report.
    A cloud run's own selection, the one it waits on, is `WizardRunAppSelectionDTO` on the run row.
    """

    program_id: str
    apps: tuple[WizardAppOption, ...]
    default_app: str
    selected_app: str
    picked_by: WizardAppPickedBy


@frozen
class WizardAppDiscovery:
    """What the wizard found in a repository on one run: its apps with their traits, and the selection."""

    repo_type: WizardRepoType
    # The monorepo tool, such as `turbo` or `pnpm`. None when there is none.
    workspace_tool: str | None
    # False when the wizard could not look at the whole repository. Its file walk stops at a cap,
    # it reads at most 50 workspace roots, and framework detection covers 50 apps in 5 seconds.
    complete: bool
    # What the wizard found: more than `apps` when the report's cap cut the list, fewer than exist when `complete` is false.
    app_count: int
    apps: tuple[WizardDiscoveredApp, ...]
    # None for a program that picks no app.
    selection: WizardAppDiscoverySelection | None


@frozen
class WizardRunAppOption(WizardAppOption):
    """One option in a cloud run's selection: an app, whether the program can run there, and whether a person can pick it."""

    # Not eligible, yet a person can pick it: the run started in it, or the wizard's reason is a guess.
    pickable: bool
    # The wizard's words for `exclusion_reason`. Null when the app is eligible.
    exclusion_label: str | None
    # The folder the run started in, which is the repository root for a cloud run.
    is_run_app: bool


@frozen
class WizardRunAppSelectionDTO:
    """
    A cloud run's selection: the options its creator can pick from, the default, and the app picked.

    The run waits for a pick while `expires_at` is set. After that it has a `selected_app`,
    or it has nothing to set up and both are None.

    The run's own state, kept on the run row, which the workflow reads before it starts the wizard.
    The settled record of a pick, from any run, is `WizardAppDiscoverySelection` in the scan's discovery report.
    """

    program_id: str
    apps: tuple[WizardRunAppOption, ...]
    default_app: str | None
    selected_app: str | None
    picked_by: WizardAppPickedBy | None
    expires_at: datetime | None
    nothing_to_set_up_reason: str | None
    nothing_to_set_up_message: str | None


@frozen
class WizardRunDTO:
    id: UUID
    team_id: int
    created_by_id: int | None
    environment: WizardRunEnvironment
    workspace: WizardWorkspace
    program: WizardProgram
    status: WizardRunStatus
    error_code: str | None
    error_message: str | None
    stage: WizardRunStage | None
    created_at: datetime
    updated_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    deadline_at: datetime | None
    created_by: WizardRunCreatorDTO | None = None
    tasks: tuple[WizardRunTaskDTO, ...] = ()
    app_selection: WizardRunAppSelectionDTO | None = None
    takes_default_app: bool = False


@frozen
class WizardInstallStatusDTO:
    run: WizardRunDTO
    pull_request_url: str | None
    next_step: str


@frozen
class ListWizardRunsInput:
    team_id: int
    statuses: tuple[WizardRunStatus, ...] = ()
    created_after: datetime | None = None
    created_by_id: int | None = None


@frozen
class CreatePullRequestArtifactInput:
    team_id: int
    run_id: UUID
    url: str
    number: int
    repository: str
    head_branch: str
    base_branch: str


@frozen
class WizardRunGitDiffArtifactDTO:
    id: UUID
    team_id: int
    run_id: UUID
    artifact_type: Literal[WizardRunArtifactType.GIT_DIFF]
    size_bytes: int
    content_hash: str
    additions: int | None
    removals: int | None
    created_at: datetime


@frozen
class WizardRunPullRequestArtifactDTO:
    id: UUID
    team_id: int
    run_id: UUID
    artifact_type: Literal[WizardRunArtifactType.PULL_REQUEST]
    url: str
    number: int
    repository: str
    head_branch: str
    base_branch: str
    created_at: datetime
    # None for artifacts stored before the pull request state was tracked.
    state: WizardPullRequestState | None = None
    merged_at: datetime | None = None
    closed_at: datetime | None = None


@frozen
class CreateNotebookArtifactInput:
    team_id: int
    run_id: UUID
    short_id: str
    dashboard_ids: tuple[int, ...]
    insight_ids: tuple[int, ...]


@frozen
class WizardRunNotebookArtifactDTO:
    """
    A notebook the setup agent created in the project, with the dashboards and insights it made for it.
    """

    id: UUID
    team_id: int
    run_id: UUID
    artifact_type: Literal[WizardRunArtifactType.NOTEBOOK]
    short_id: str
    dashboard_ids: tuple[int, ...]
    insight_ids: tuple[int, ...]
    created_at: datetime


@frozen
class WizardSpendRange:
    low: float
    high: float

    def __post_init__(self) -> None:
        if self.low < 0 or self.low > self.high:
            raise ValueError("A spend range needs 0 <= low <= high")


@frozen
class WizardSpendProjectionItem:
    """One recommendation. `effort` is code, setting or billing; `fixed_in` is pr or notebook."""

    id: str
    title: str
    billing_type: str
    unit: str
    volume_before: float
    volume_after: WizardSpendRange
    saving_monthly: WizardSpendRange
    evidence: str
    tradeoff: str
    effort: str
    fixed_in: str


@frozen
class WizardSpendProjection:
    currency: str
    baseline_monthly: float
    saving_monthly: WizardSpendRange
    items: tuple[WizardSpendProjectionItem, ...]
    priced_at: datetime


@frozen
class WizardRunSpendProjectionArtifactDTO:
    """
    Monthly savings for the changes a spend audit suggests, priced from the organization's billing tiers.
    """

    id: UUID
    team_id: int
    run_id: UUID
    artifact_type: Literal[WizardRunArtifactType.SPEND_PROJECTION]
    currency: str
    baseline_monthly: float
    saving_monthly: WizardSpendRange
    items: tuple[WizardSpendProjectionItem, ...]
    priced_at: datetime
    created_at: datetime


type WizardRunArtifactDTO = (
    WizardRunGitDiffArtifactDTO
    | WizardRunPullRequestArtifactDTO
    | WizardRunNotebookArtifactDTO
    | WizardRunSpendProjectionArtifactDTO
)


@frozen
class WizardScanSignal:
    # Free-form so the wizard can add a signal type without a backend change.
    source: str
    name: str
    file: str | None


@frozen
class WizardScanTool:
    kind: str
    signals: tuple[WizardScanSignal, ...]
    # Path of the app that uses the tool, from the workspace root.
    app: str | None = None


@frozen
class RecordWizardScanInput:
    team_id: int
    created_by_id: int | None
    session_id: str
    program: str
    wizard_version: str
    workspace_fingerprint: str
    scanned_at: datetime
    tools: tuple[WizardScanTool, ...]
    # False when the wizard could not walk the whole workspace, so a missing tool may not be gone.
    complete: bool = True
    discovery: WizardAppDiscovery | None = None


@frozen
class WizardScanResult:
    id: UUID
    # False when the session already reported this scan, so nothing was written.
    created: bool


@frozen
class WizardDetectedWarehouseSource:
    kind: str
    warehouse_source_type: str
    first_seen_at: datetime
    last_seen_at: datetime
