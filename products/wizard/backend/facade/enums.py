"""
Exported enums for wizard.

If an enum appears in a contract dataclass field, it belongs here.
Internal-only constants (DB magic values, feature flags) stay in
the implementation (logic.py, models.py).
"""

from enum import StrEnum

from posthog.enums import LabeledStrEnum


class WizardSessionRunPhase(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    COMPLETED = "completed"
    ERROR = "error"


class WizardSessionTaskStatus(StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"

    # These are not currently used, but we want to reserve them for future use.
    FAILED = "failed"
    CANCELED = "canceled"


# Each label repeats its value, because the API documents these choices as plain values.
class WizardTaskStatus(LabeledStrEnum):
    CREATED = "created", "created"
    RUNNING = "running", "running"
    COMPLETED = "completed", "completed"
    FAILED = "failed", "failed"


class WizardRunStatus(LabeledStrEnum):
    CREATED = "created", "created"
    RUNNING = "running", "running"
    COMPLETED = "completed", "completed"
    FAILED = "failed", "failed"
    CANCELLED = "cancelled", "cancelled"


class WizardRunDispatchStatus(StrEnum):
    PENDING = "pending"
    DISPATCHED = "dispatched"


class WizardRunStage(LabeledStrEnum):
    DISPATCHING = "dispatching", "dispatching"
    PROVISIONING = "provisioning", "provisioning"
    PREPARING_WORKSPACE = "preparing_workspace", "preparing_workspace"
    SELECTING_PROJECT = "selecting_project", "selecting_project"
    EXECUTING_WIZARD = "executing_wizard", "executing_wizard"
    CREATING_ARTIFACTS = "creating_artifacts", "creating_artifacts"


class WizardWorkerCleanupStatus(StrEnum):
    ACTIVE = "active"
    PENDING = "pending"
    CLEANED = "cleaned"
    FAILED = "failed"


class WizardRunEnvironment(StrEnum):
    LOCAL = "local"
    CLOUD = "cloud"


class WizardWorkspaceType(StrEnum):
    LOCAL_FOLDER = "local_folder"
    GIT_REPOSITORY = "git_repository"


class WizardRunErrorCode(StrEnum):
    TIMEOUT = "timeout"
    PROVISIONING_FAILED = "provisioning_failed"
    REPOSITORY_ACCESS_FAILED = "repository_access_failed"
    WORKSPACE_PREPARATION_FAILED = "workspace_preparation_failed"
    EXECUTION_FAILED = "execution_failed"
    ARTIFACT_CREATION_FAILED = "artifact_creation_failed"
    DISPATCH_FAILED = "dispatch_failed"


class WizardRunArtifactType(StrEnum):
    GIT_DIFF = "git_diff"
    PULL_REQUEST = "pull_request"


class WizardPullRequestState(LabeledStrEnum):
    OPEN = "open", "open"
    DRAFT = "draft", "draft"
    MERGED = "merged", "merged"
    CLOSED = "closed", "closed"


class WizardRepoType(LabeledStrEnum):
    """How many projects a repository holds."""

    # Several projects, usually managed by a monorepo tool such as `turbo` or `pnpm`.
    MONOREPO = "monorepo", "monorepo"
    # One project at the repository root.
    SINGLE = "single", "single"


class WizardProjectTraitSource(LabeledStrEnum):
    """Where the wizard got the value of a project's trait."""

    # Rules that read manifests and marker files. No model is asked.
    STATIC = "static", "static"
    # The wizard's Decisions model call, which also ranks the projects.
    DECISIONS = "decisions", "decisions"
    # An agent that reads the repository.
    AGENTIC = "agentic", "agentic"
    # An answer a person gave on a wizard screen.
    PERSON = "person", "person"


class WizardRunProjectPickedBy(LabeledStrEnum):
    """Who picked the project a cloud run works in from its selection."""

    # The run's creator, on the project picker in PostHog.
    PERSON = "person", "person"
    # Nobody: the run took the selection's default.
    DEFAULT = "default", "default"


class WizardProjectPickedBy(LabeledStrEnum):
    """Who picked the project a run works in from its selection."""

    # A person, on the project picker in the terminal or in PostHog.
    PERSON = "person", "person"
    # Whoever started the run, with `--project`.
    CALLER = "caller", "caller"
    # Nobody: the run took the selection's default.
    DEFAULT = "default", "default"
